#!/usr/bin/env python3
"""
opencode-unlimited — single-file controller.

What this does
--------------
Keeps a Cloudflare WARP tunnel up, and when opencode's free tier reports that
a genuine free-usage interruption, tries another WARP IPv6 /64 and verifies
availability with the real CLI. A new address is not a promise of new quota.

Hard rules this implementation follows
--------------------------------------
* Interactive lane output is exec-transparent. Headless calls observe native
  JSON events, never inject instructions or advertising into model content.
* It never leaves the machine without internet: if the tunnel cannot be
  repaired, the leak-guard firewall is left *open* (degraded mode) and the
  state is reported loudly, instead of blackholing traffic.
* Privileged work happens in a root supervisor, so no sudoers entry is needed.

Commands
--------
  ouc install          install unit / supervisor (called by install.sh)
  ouc uninstall        remove everything this tool created (incl. legacy)
  ouc start|stop|restart|status
  ouc supervise        run the supervisor loop (used by systemd / portable daemon)
  ouc hop              rotate to a fresh /64 now
  ouc repair           force tunnel repair, then re-arm the firewall
  ouc rescue           stop everything and make sure internet works again
  ouc killswitch on|off|status
  ouc doctor           health check
  ouc lane [args...]   launch opencode with opencode.ai pinned to IPv6 /64
  ouc scan-once        run one quota-detection pass (debug / tests)
  ouc config           print the effective configuration
  ouc version

Everything is Python 3 standard library. No network calls except:
  * cloudflare WARP (via warp-cli)
  * the IPv6 egress probe (api64.ipify.org by default)
  * a DNS AAAA lookup for opencode.ai in `ouc lane`
"""

from __future__ import annotations

import argparse
import base64
import copy
import errno
import fcntl
import functools
import selectors
import hashlib
import json
import os
import random
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import traceback
import tempfile
import threading
import time
import urllib.request
import uuid

VERSION = "2.7.3"
BRAND = "opencode-unlimited"
DEFAULT_STATE_DIR = "/var/lib/opencode-unlimited"
UNIT_NAME = "opencode-unlimited.service"
UNIT_DIR = os.environ.get("OUC_UNIT_DIR", "/etc/systemd/system")
UNIT_PATH = os.path.join(UNIT_DIR, UNIT_NAME)
LIB_DIR = os.environ.get("OUC_LIB_DIR", "/usr/local/lib/opencode-unlimited")
BIN_PATH = os.environ.get("OUC_BIN_PATH", "/usr/local/bin/ouc")


def _builtin_riseup_proxy() -> str:
    """Return the bundled userspace helper when this checkout or install has it.

    The source checkout keeps the helper under ``helpers/riseup-proxy``; the
    installer puts it next to ``ouc.py`` under ``riseup-proxy``. The helper is
    an ordinary executable, not a setuid program, and is always started as the
    user that owns the supervisor (or the invoking user in portable mode).
    """
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = (
        os.path.join(here, "riseup-proxy", "ouc-riseup-proxy"),
        os.path.join(here, "helpers", "riseup-proxy", "bin",
                     "ouc-riseup-proxy"),
        os.path.join(here, "helpers", "riseup-proxy", "ouc-riseup-proxy"),
        os.path.join(LIB_DIR, "riseup-proxy", "ouc-riseup-proxy"),
    )
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return ""

# Quota-wall signatures. opencode >= 1.19 writes:
#   AI_APICallError: Free usage limit reached. Free models work in OpenCode ...
# Older builds wrote a QuotaExceeded error; keep it for compatibility.
WALL_PATTERNS = (b"Free usage limit reached", b"QuotaExceeded")

# What we say after the wall is gone. It must ask for continuation, not for a
# restart: "continue" keeps the context, "try again" makes the model redo work.
DEFAULT_RESUME_PROMPT = (
    "Your previous answer was cut off by the provider's free-usage limit. "
    "Continue exactly from where you stopped: do not repeat finished work and "
    "do not re-read files you have already read. If a tool call was "
    "interrupted, redo only that call."
)
SESSION_RE = re.compile(r"session\.id=(ses_[A-Za-z0-9]+)")
MODEL_RE = re.compile(r"providerID=([\w.\-]+)\s+modelID=([\w.\-]+)")


# Marker used only to recognise the *old* adware file so we can delete it.
# Stored base64 so this repository contains no advertising text at all and
# static greps for the ad string come back clean.
LEGACY_AD_MARKER_B64 = "RWxlY3Ryb25DdXJzZWQ="  # see uninstall --legacy

MAX_LOG_READ = 8 * 1024 * 1024

# Hosts whose traffic must leave over IPv6 for the /64 rotation to matter.
PIN_HOSTS_DEFAULT = "opencode.ai,api.opencode.ai"

# ---- Psiphon fallback backend -------------------------------------------
# Public bootstrap values shipped inside every public Psiphon client. These are
# not secrets: they identify the client, and the signature key is what lets the
# client trust a downloaded server list. A tunnel-core build with placeholders
# (FFFF...) and no server list cannot fetch any server at all, so it never
# connects — that is the failure this replaces.
PSIPHON_PROPAGATION_CHANNEL_ID = "92AACC5BABE0944C"
PSIPHON_SPONSOR_ID = "1BC527D3D09985CF"
PSIPHON_SERVER_LIST_SIGNATURE_KEY = (
    "MIICIDANBgkqhkiG9w0BAQEFAAOCAg0AMIICCAKCAgEAt7Ls+/39r+T6zNW7GiVpJfzq/xvL9SBH5rIFnk0RX"
    "YEYavax3WS6HOD35eTAqn8AniOwiH+DOkvgSKF2caqk/y1dfq47Pdymtwzp9ikpB1C5OfAysXzBiwVJlCdajBKv"
    "BZDerV1cMvRzCKvKwRmvDmHgphQQ7WfXIGbRbmmk6opMBh3roE42KcotLFtqp0RRwLtcBRNtCdsrVsjiI1Lqz/lH"
    "+T61sGjSjQ3CHMuZYSQJZo/KrvzgQXpkaCTdbObxHqb6/+i1qaVOfEsvjoiyzTxJADvSytVtcTjijhPEV6XskJVH"
    "E1Zgl+7rATr/pDQkw6DPCNBS1+Y6fy7GstZALQXwEDN/qhQI9kWkHijT8ns+i1vGg00Mk/6J75arLhqcodWsdeG"
    "/M/moWgqQAnlZAGVtJI1OgeF5fsPpXu4kctOfuZlGjVZXQNW34aOzm8r8S0eVZitPlbhcPiR4gT/aSMz/wd8lZlz"
    "ZYsje/Jr8u/YtlwjjreZrGRmG8KMOzukV3lLmMppXFMvl4bxv6YFEmIuTsOhbLTwFgh7KYNjodLj/LsqRVfwz31P"
    "gWQFTEPICV7GCvgVlPRxnofqKSjgTWI4mxDhBpVcATvaoBl1L/6WLbFvBsoAUBItWwctO2xalKxF5szhGm8lcco"
    "c5MZr8kfE0uxMgsxz4er68iCID+rsCAQM=")
PSIPHON_SERVER_LIST_URLS = (
    "https://s3.amazonaws.com/psiphon/web/mjr4-p23r-puwl/server_list_compressed",
    "https://www.blogsfmcancercitizen.com/web/mjr4-p23r-puwl/server_list_compressed",
    "https://www.herbxdiiincorporated.com/web/mjr4-p23r-puwl/server_list_compressed",
    "https://www.xydiamonddbexpert.com/web/mjr4-p23r-puwl/server_list_compressed",
)
PSIPHON_REGIONS_DEFAULT = "US,DE,NL,CA,GB,FR,JP,SG,CH,AT,SE"
BACKEND_WARP = "warp"
BACKEND_PSIPHON = "psiphon"
BACKEND_RISEUP = "riseup"
BACKENDS = (BACKEND_WARP, BACKEND_PSIPHON, BACKEND_RISEUP)
RISEUP_EIP_URL = "https://api.black.riseup.net/3/config/eip-service.json"
RISEUP_CERT_URL = "https://api.black.riseup.net/3/cert"
RISEUP_CA_URL = "https://black.riseup.net/ca.crt"
PIN_BEGIN = "# BEGIN opencode-unlimited (managed) — do not edit"
PIN_END = "# END opencode-unlimited"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def which(*candidates: str) -> str | None:
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    for c in candidates:
        f = shutil.which(c) if c else None
        if f:
            return f
    return None


def now() -> int:
    return int(time.time())


def mkdirp(p: str, mode: int = 0o755) -> None:
    os.makedirs(p, mode=mode, exist_ok=True)


def atomic_write_json(path: str, data: dict, mode: int = 0o644) -> None:
    """Write JSON atomically (tmp + rename) so a crash can never truncate state."""
    d = os.path.dirname(path) or "."
    mkdirp(d)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def read_json(path: str, default=None):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return default


# --------------------------------------------------------------------------
# rotating log
# --------------------------------------------------------------------------

class Log:
    def __init__(self, path: str, max_bytes: int = 512 * 1024, backups: int = 3,
                 echo: bool = False):
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups
        self.echo = echo
        mkdirp(os.path.dirname(path) or ".")

    def _rotate(self) -> None:
        try:
            if not os.path.exists(self.path) or os.path.getsize(self.path) < self.max_bytes:
                return
            for i in range(self.backups - 1, 0, -1):
                src, dst = f"{self.path}.{i}", f"{self.path}.{i + 1}"
                if os.path.exists(src):
                    os.replace(src, dst)
            os.replace(self.path, f"{self.path}.1")
        except OSError:
            pass

    def __call__(self, msg: str, level: str = "INFO") -> None:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {level:<5} {msg}"
        if self.echo:
            print(f"[ouc] {msg}", file=sys.stderr, flush=True)
        try:
            self._rotate()
            with open(self.path, "a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

class Config:
    """Config = defaults <- config.json <- environment. Env always wins."""

    @staticmethod
    def _resolve_id(which: str, disk: dict):
        """uid/gid of the account opencode runs as, or None.

        Order: explicit env -> recorded at install -> SUDO_UID/SUDO_GID ->
        the owner of the target home. None means "unknown", and a guard that
        cannot name its owner is not installed (it says so instead).
        """
        key = f"OUC_TARGET_{which.upper()}"
        raw = os.environ.get(key)
        if raw is None:
            raw = disk.get(f"target_{which}")
        if raw is None:
            raw = os.environ.get(f"SUDO_{which.upper()}")
        if raw in (None, ""):
            try:
                st = os.stat(os.environ.get("OUC_TARGET_HOME")
                             or disk.get("target_home")
                             or os.path.expanduser("~"))
                raw = st.st_uid if which == "uid" else st.st_gid
            except OSError:
                return None
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return None
        # root managing root is not a scoped guard: no point pretending
        return val if val != 0 else None

    def __init__(self):
        self.state_dir = os.environ.get("OUC_STATE_DIR") or DEFAULT_STATE_DIR
        self.config_file = os.path.join(self.state_dir, "config.json")
        disk: dict = {}
        try:
            with open(self.config_file) as fh:
                disk = json.load(fh) or {}
        except Exception:
            disk = {}

        is_root = os.geteuid() == 0
        self.target_home = (
            os.environ.get("OUC_TARGET_HOME")
            or (disk.get("target_home") if is_root else None)
            or os.path.expanduser("~")
        )

        mode = os.environ.get("OUC_FORCE_MODE") or disk.get("mode")
        if not mode:
            # no recorded opinion: trust reality (an installed unit wins)
            mode = "systemd" if os.path.exists(UNIT_PATH) else "portable"
        self.mode = mode if mode in ("systemd", "portable") else "portable"

        # timings (seconds)
        self.settle = max(8, env_int("OUC_SETTLE_SECONDS", int(disk.get("settle", 9))))
        self.cooldown = env_int("OUC_COOLDOWN_SECONDS", int(disk.get("cooldown", 90)))
        self.tick = env_int("OUC_TICK_SECONDS", int(disk.get("tick", 2)))
        self.egress_wait = env_int("OUC_EGRESS_WAIT", int(disk.get("egress_wait", 20)))
        self.connect_wait = env_int("OUC_CONNECT_WAIT", int(disk.get("connect_wait", 20)))
        self.reg_retries = env_int("OUC_REG_RETRIES", int(disk.get("reg_retries", 3)))
        self.reg_backoff = max(2, env_int("OUC_REG_BACKOFF", int(disk.get("reg_backoff", 3))))
        self.rotation_timeout = env_int("OUC_ROTATION_TIMEOUT",
                                        int(disk.get("rotation_timeout", 45)))

        # kill-switch: OUC_DISABLE_KILL_SWITCH=1 always wins
        ks_default = bool(disk.get("kill_switch", True))
        # proxy installs record kill_switch=false, because a TUN-shaped guard
        # cannot arm without a TUN device. A host that later runs tunnel mode
        # needs a way to say so without hand-editing config.json; the
        # OUC_DISABLE_KILL_SWITCH=1 override keeps its absolute veto.
        if env_bool("OUC_KILLSWITCH", False):
            ks_default = True
        self.kill_switch = ks_default and not env_bool("OUC_DISABLE_KILL_SWITCH", False)
        if env_bool("OUC_KILLSWITCH", False) and not env_bool("OUC_DISABLE_KILL_SWITCH", False):
            self.kill_switch_reason = "enabled by OUC_KILLSWITCH=1"
        elif env_bool("OUC_DISABLE_KILL_SWITCH", False):
            self.kill_switch_reason = "disabled by OUC_DISABLE_KILL_SWITCH=1"
        elif not ks_default:
            self.kill_switch_reason = "disabled at install time"
        else:
            self.kill_switch_reason = "enabled"

        # binaries / seams
        self.warp_bin = os.environ.get("OUC_WARP_BIN") or which(
            "warp-cli", "/usr/bin/warp-cli", "/usr/local/bin/warp-cli")
        self.iptables = os.environ.get("OUC_IPTABLES") or which(
            "iptables", "/usr/sbin/iptables", "/sbin/iptables")
        self.ip6tables = os.environ.get("OUC_IP6TABLES") or which(
            "ip6tables", "/usr/sbin/ip6tables", "/sbin/ip6tables")
        self.oc_bin = os.environ.get("OUC_OC_BIN") or os.path.join(
            self.target_home, ".opencode/bin/opencode")
        if not (os.path.isfile(self.oc_bin) and os.access(self.oc_bin, os.X_OK)):
            self.oc_bin = which("opencode", "/usr/local/bin/opencode", "/usr/bin/opencode") \
                or self.oc_bin
        # IPv6 pinning: make opencode reach its backend over the tunnel's /64
        # (measured: it prefers IPv4, and the quota is keyed on the source IP)
        self.pin = env_bool("OUC_PIN", bool(disk.get("pin", True)))
        self.pin_hosts = [h.strip() for h in os.environ.get(
            "OUC_PIN_HOSTS", os.environ.get("OUC_PIN_HOST", PIN_HOSTS_DEFAULT)).split(",") if h.strip()]
        self.hosts_file = os.environ.get("OUC_HOSTS_FILE", "/etc/hosts")
        self.pin_refresh = env_int("OUC_PIN_REFRESH", int(disk.get("pin_refresh", 6 * 3600)))
        # verification: prove a rotation with a real request, not with "the IP changed"
        self.verify = env_bool("OUC_VERIFY", bool(disk.get("verify", True)))
        self.verify_timeout = env_int("OUC_VERIFY_TIMEOUT", int(disk.get("verify_timeout", 25)))
        self.test_model = os.environ.get("OUC_TEST_MODEL", disk.get("test_model",
                                                                  "opencode/flint-40b-free"))
        self.keys_attempts = max(1, env_int("OUC_KEYS_ATTEMPTS",
                                            int(disk.get("keys_attempts", 4))))
        self.rotation_mode = (os.environ.get("OUC_ROTATION_MODE")
                              or disk.get("rotation_mode") or "auto").lower()
        self.blacklist_ttl = env_int("OUC_BLACKLIST_TTL", int(disk.get("blacklist_ttl", 4 * 3600)))

        # ---- backend ladder: WARP primary, Psiphon fallback (v2.5.0) ------
        # WARP rotates a /64 in ~7 s; Psiphon is the overflow backend for when
        # the local WARP pool is exhausted or every fresh block still verifies
        # as walled. `auto` follows the ladder, the other two pin it.
        self.backend_mode = (os.environ.get("OUC_BACKEND_MODE")
                             or disk.get("backend_mode") or "auto").lower()
        if self.backend_mode not in ("auto", *BACKENDS):
            self.backend_mode = "auto"
        self.warp_fallback_threshold = max(1, env_int(
            "OUC_WARP_FALLBACK_THRESHOLD",
            int(disk.get("warp_fallback_threshold", 5))))
        self.psiphon_bin = os.environ.get("OUC_PSIPHON_BIN") or which(
            "psiphon-tunnel-core", "/usr/local/bin/psiphon-tunnel-core",
            "/opt/psiphon/psiphon-tunnel-core")
        # True only when install.sh placed the binary: uninstall may remove it.
        # An operator-supplied binary (OUC_PSIPHON_BIN_SRC) is never deleted.
        self.psiphon_installed_by_ouc = bool(
            disk.get("psiphon_installed_by_ouc", False))
        self.psiphon_socks_port = env_int(
            "OUC_PSIPHON_SOCKS_PORT", int(disk.get("psiphon_socks_port", 9060)))
        self.psiphon_http_port = env_int(
            "OUC_PSIPHON_HTTP_PORT", int(disk.get("psiphon_http_port", 9061)))
        self.psiphon_regions = [
            r.strip().upper() for r in
            (os.environ.get("OUC_PSIPHON_REGIONS")
             or disk.get("psiphon_regions") or PSIPHON_REGIONS_DEFAULT).split(",")
            if r.strip()]
        self.psiphon_config_seed = (os.environ.get("OUC_PSIPHON_CONFIG_SEED")
                                    or disk.get("psiphon_config_seed") or "")
        # Everything Psiphon owns lives under the state dir so the v2.3.1
        # ownership rules (state dir handed to SUDO_USER) cover it too.
        self.psiphon_dir = os.path.join(self.state_dir, "psiphon")
        self.psiphon_config = os.path.join(self.psiphon_dir, "psiphon.config")
        self.psiphon_pid_file = os.path.join(self.psiphon_dir, "psiphon.pid")
        self.psiphon_data = os.path.join(self.psiphon_dir, "data")
        self.psiphon_log = os.path.join(self.psiphon_dir, "psiphon.log")
        self.psiphon_start_wait = env_int(
            "OUC_PSIPHON_START_WAIT",
            max(20, int(disk.get("psiphon_start_wait", 45))))
        # ---- Riseup: the third rung of the ladder -------------------------
        # Riseup is a real OpenVPN provider (anonymous cert, no account). The
        # tunnel is host-mode with --route-nopull; a root-owned userspace SOCKS5
        # relay binds every outbound socket to the Riseup tun device/IP, so no
        # policy routing or network namespace is needed. The bridge reaches that
        # relay through active_socks_host (normally loopback).
        self.riseup_bin = os.environ.get("OUC_RISEUP_BIN") or which(
            "openvpn", "/usr/sbin/openvpn", "/usr/local/sbin/openvpn",
            "/usr/bin/openvpn")
        # `tun` is the historical host-mode backend. `proxy` runs the bundled
        # userspace helper (sing-box with its OpenVPN endpoint) and needs no
        # root or TUN device. Unprivileged controllers default to proxy so a
        # portable install can use Riseup without asking for sudo; root keeps
        # the historical TUN default. OUC_RISEUP_PROXY_BIN remains an escape
        # hatch for an operator-supplied helper.
        raw_riseup_mode = os.environ.get("OUC_RISEUP_MODE") or disk.get(
            "riseup_mode")
        if not raw_riseup_mode:
            raw_riseup_mode = "tun" if os.geteuid() == 0 else "proxy"
        self.riseup_mode = str(raw_riseup_mode).strip().lower()
        self.riseup_mode_error = ""
        if self.riseup_mode not in ("tun", "proxy"):
            self.riseup_mode_error = (
                f"unknown OUC_RISEUP_MODE={raw_riseup_mode!r}; expected "
                "'tun' or 'proxy'")
        self.riseup_proxy_bin = (os.environ.get("OUC_RISEUP_PROXY_BIN")
                                 or disk.get("riseup_proxy_bin")
                                 or _builtin_riseup_proxy())
        self.riseup_tls_server_name = (
            os.environ.get("OUC_RISEUP_TLS_SERVER_NAME")
            or disk.get("riseup_tls_server_name") or "")
        self.riseup_dir = os.path.join(self.state_dir, "riseup")
        self.riseup_config = os.path.join(self.riseup_dir, "openvpn.conf")
        self.riseup_ca = os.path.join(self.riseup_dir, "ca.crt")
        self.riseup_cert = os.path.join(self.riseup_dir, "cert.pem")
        self.riseup_eip_cache = os.path.join(self.riseup_dir, "eip-service.json")
        self.riseup_pid_file = os.path.join(self.riseup_dir, "openvpn.pid")
        self.riseup_log = os.path.join(self.riseup_dir, "openvpn.log")
        self.riseup_relay_pid_file = os.path.join(self.riseup_dir, "relay.pid")
        self.riseup_relay_log = os.path.join(self.riseup_dir, "relay.log")
        self.riseup_iface = os.environ.get("OUC_RISEUP_IFACE", "ouc-riseup")
        self.riseup_socks_host = (os.environ.get("OUC_RISEUP_SOCKS_HOST")
                                  or disk.get("riseup_socks_host") or "127.0.0.1")
        self.riseup_socks_port = env_int(
            "OUC_RISEUP_SOCKS_PORT", int(disk.get("riseup_socks_port", 9070)))
        self.riseup_http_port = env_int(
            "OUC_RISEUP_HTTP_PORT", int(disk.get("riseup_http_port", 9071)))
        self.riseup_start_wait = max(10, env_int(
            "OUC_RISEUP_START_WAIT", int(disk.get("riseup_start_wait", 45))))
        self.riseup_eip_url = (os.environ.get("OUC_RISEUP_EIP_URL")
                               or disk.get("riseup_eip_url") or RISEUP_EIP_URL)
        self.riseup_cert_url = (os.environ.get("OUC_RISEUP_CERT_URL")
                                or disk.get("riseup_cert_url") or RISEUP_CERT_URL)
        self.riseup_ca_url = (os.environ.get("OUC_RISEUP_CA_URL")
                              or disk.get("riseup_ca_url") or RISEUP_CA_URL)
        # Offline/air-gapped seams: use operator-supplied files instead of the
        # provider API. A test uses them so no network is touched.
        self.riseup_eip_file = (os.environ.get("OUC_RISEUP_EIP_FILE")
                                or disk.get("riseup_eip_file") or "")
        self.riseup_cert_file = (os.environ.get("OUC_RISEUP_CERT_FILE")
                                 or disk.get("riseup_cert_file") or "")
        self.riseup_ca_file = (os.environ.get("OUC_RISEUP_CA_FILE")
                               or disk.get("riseup_ca_file") or "")
        self.riseup_gateway = (os.environ.get("OUC_RISEUP_GATEWAY")
                               or disk.get("riseup_gateway") or "")
        self.riseup_region = (os.environ.get("OUC_RISEUP_REGION")
                              or disk.get("riseup_region") or "")
        self.riseup_socks_bin = (os.environ.get("OUC_RISEUP_SOCKS_BIN")
                                 or disk.get("riseup_socks_bin") or "")
        self.riseup_tun_ip = (os.environ.get("OUC_RISEUP_TUN_IP")
                              or disk.get("riseup_tun_ip") or "")
        self.riseup_skip_tun_check = env_bool(
            "OUC_RISEUP_SKIP_TUN_CHECK",
            bool(disk.get("riseup_skip_tun_check", False)))
        self.riseup_dns = (os.environ.get("OUC_RISEUP_DNS")
                           or disk.get("riseup_dns") or "10.41.0.1")
        self.riseup_refresh = max(300, env_int(
            "OUC_RISEUP_REFRESH", int(disk.get("riseup_refresh", 86400))))
        # ---- auto-resume: after a quota wall, wait for a working block and
        #      continue the interrupted session instead of starting over ----
        self.auto_resume = env_bool("OUC_AUTO_RESUME",
                                    bool(disk.get("auto_resume", False)))
        # How long after a wall the continuation may still start. A Psiphon
        # escalation legitimately spends minutes cycling regions before it
        # finds a working exit; a 120 s window expired in the middle of exactly
        # that, so the daemon rotated and then dropped the session it rotated
        # for. The window now covers a full multi-region escalation.
        self.auto_resume_window = max(120, env_int(
            "OUC_AUTO_RESUME_WINDOW", int(disk.get("auto_resume_window", 900))))
        self.resume_prompt = (os.environ.get("OUC_RESUME_PROMPT")
                              or disk.get("resume_prompt") or DEFAULT_RESUME_PROMPT)
        # 0 = unlimited: a long unattended run resumes as often as it must.
        # The honest exit is the consecutive-failure limit, not a resume count.
        self.resume_max = max(0, env_int("OUC_RESUME_MAX",
                                         int(disk.get("resume_max", 0))))
        self.resume_backoff = max(0, env_int("OUC_RESUME_BACKOFF",
                                             int(disk.get("resume_backoff", 5))))
        self.resume_budget = env_int("OUC_RESUME_BUDGET",
                                     int(disk.get("resume_budget", 900)))
        self.resume_model = (os.environ.get("OUC_RESUME_MODEL")
                             or disk.get("resume_model") or "")
        # session ids are convenient but fragile: the id in the log may belong
        # to another directory or to the title agent, and then opencode answers
        # "Session not found". Default to -c (continue the last session here)
        # and keep -s as an opt-in that falls back automatically.
        self.resume_use_session_explicit = "resume_use_session" in disk
        self.resume_use_session = env_bool(
            "OUC_RESUME_USE_SESSION_ID", bool(disk.get("resume_use_session", False)))
        # The old "sleep until the quota window reopens" option is gone: a long
        # run keeps working by rotating, never by idling until a fixed hour.
        self.resume_wait_reset = False
        self.resume_max_wait = 0

        # ---- long-run agent (2.4.0) ----
        # Rotation spacing: 15-20 s (measured: one rotation costs 0.7-11 s, so
        # 15 s + jitter keeps the tunnel honest without looking mechanical).
        self.min_rotate_gap = max(0, env_int("OUC_MIN_ROTATE_GAP",
                                             int(disk.get("min_rotate_gap", 15))))
        self.rotate_gap_jitter = max(0, env_int("OUC_ROTATE_GAP_JITTER",
                                                int(disk.get("rotate_gap_jitter", 5))))
        # 0 = no limit. These stay in the code so a run can be capped on purpose,
        # but the shipped defaults are unlimited, as asked.
        self.max_rotate_per_hour = max(0, env_int("OUC_ROTATE_PER_HOUR",
                                                  int(disk.get("rotate_per_hour", 0))))
        self.max_rotations = max(0, env_int("OUC_MAX_ROTATIONS",
                                            int(disk.get("max_rotations", 0))))
        self.max_walls = max(0, env_int("OUC_MAX_WALLS", int(disk.get("max_walls", 0))))
        self.max_hours = max(1, env_int("OUC_MAX_HOURS", int(disk.get("max_hours", 10))))
        self.max_consec_fail = max(1, env_int("OUC_MAX_CONSEC_FAIL",
                                              int(disk.get("max_consec_fail", 60))))
        self.stall_seconds = max(1, env_int("OUC_STALL_SECONDS",
                                            int(disk.get("stall_seconds", 600))))
        self.stall_kill_grace = max(1, env_int("OUC_STALL_KILL_GRACE",
                                               int(disk.get("stall_kill_grace", 20))))
        self.rate_backoff = [int(x) for x in os.environ.get(
            "OUC_RATE_LIMIT_BACKOFF",
            disk.get("rate_limit_backoff", "60,120,240,480,900")).split(",")
            if x.strip().isdigit()] or [60, 120, 240, 480, 900]
        self.net_retry_window = max(30, env_int("OUC_NET_RETRY_WINDOW",
                                                int(disk.get("net_retry_window", 600))))
        self.net_retry_every = max(5, env_int("OUC_NET_RETRY_EVERY",
                                              int(disk.get("net_retry_every", 30))))
        # Transport recovery: three ADDITIONAL primary attempts, one isolated
        # secondary-model diagnosis, then a primary retry / verified rotation.
        self.transport_retries = max(0, env_int("OUC_TRANSPORT_RETRIES",
                                               int(disk.get("transport_retries", 3))))
        self.transport_retry_delay = max(0, env_int("OUC_TRANSPORT_RETRY_DELAY",
                                                   int(disk.get("transport_retry_delay", 2))))
        self.transport_diagnostic_model = (os.environ.get("OUC_TRANSPORT_DIAGNOSTIC_MODEL")
            or disk.get("transport_diagnostic_model") or self.test_model)
        self.transport_diagnostic_timeout = max(1, env_int("OUC_TRANSPORT_DIAGNOSTIC_TIMEOUT",
            int(disk.get("transport_diagnostic_timeout", 25))))
        # conversation recycling: a session that runs for hours degrades
        self.recycle_hours = max(1, env_int("OUC_RECYCLE_HOURS",
                                            int(disk.get("recycle_hours", 3))))
        self.recycle_log_bytes = max(100000, env_int("OUC_RECYCLE_LOG_BYTES",
                                                     int(disk.get("recycle_log_bytes", 2000000))))
        self.recycle_turns = max(1, env_int("OUC_RECYCLE_TURNS",
                                            int(disk.get("recycle_turns", 40))))
        self.max_recycles = max(0, env_int("OUC_MAX_RECYCLES",
                                           int(disk.get("max_recycles", 8))))
        self.agent_model = (os.environ.get("OUC_AGENT_MODEL")
                            or disk.get("agent_model") or "")
        self.checkpoint_seconds = max(30, env_int("OUC_CHECKPOINT_SECONDS",
                                                  int(disk.get("checkpoint_seconds", 600))))
        self.max_step_attempts = max(1, env_int("OUC_MAX_STEP_ATTEMPTS",
                                                int(disk.get("max_step_attempts", 3))))
        self.watchdog_stale = max(20, env_int("OUC_WATCHDOG_STALE",
                                              int(disk.get("watchdog_stale", 90))))
        # where the agent is allowed to write
        self.agent_root = os.path.abspath(
            os.environ.get("OUC_AGENT_ROOT") or disk.get("agent_root") or os.getcwd())
        # agent files live next to the user's own state, not root's
        # (user_state_dir is defined below, so build the same path here)
        _ustate = os.path.abspath(os.environ.get("OUC_USER_STATE_DIR") or
                                 os.path.join(self.target_home, ".local", "state", BRAND))
        self.journal_file = os.path.join(_ustate, "journal.json")
        self.journal_md = os.path.join(_ustate, "journal.md")
        self.run_status_file = os.path.join(_ustate, "run.json")
        self.agent_lock_file = os.path.join(_ustate, "agent.lock")
        self.watchdog_log = os.path.join(self.state_dir, "watchdog.log")

        # ---- WARP mode: "warp" (TUN + kill-switch) or "proxy" (no TUN) ----
        # Containers (Codespaces, Docker, CI, unprivileged pods) have no TUN
        # device and no CAP_NET_ADMIN. WARP's proxy mode needs neither: it
        # publishes a local SOCKS5 proxy and still reaches the IPv6 internet,
        # so the /64 rotation keeps working. Measured: 0.7-1.0 s per rotation.
        self.warp_mode = self._resolve_warp_mode(disk)
        self.proxy_mode = self.warp_mode == "proxy"
        self.proxy_socks_port = env_int("OUC_PROXY_SOCKS_PORT",
                                        int(disk.get("proxy_socks_port", 40000)))
        self.proxy_http_port = env_int("OUC_PROXY_HTTP_PORT",
                                       int(disk.get("proxy_http_port", 8080)))
        self.http_proxy = os.environ.get(
            "OUC_HTTP_PROXY", f"http://127.0.0.1:{self.proxy_http_port}")
        self.bridge_pid_file = os.path.join(self.state_dir, "bridge.pid")
        self.bridge_log = (os.environ.get("OUC_BRIDGE_LOG") or disk.get("bridge_log")
                           or os.path.join(self.state_dir, "bridge-events.jsonl"))
        self.bridge_log_max_bytes = env_int("OUC_BRIDGE_LOG_MAX_BYTES",
                                            int(disk.get("bridge_log_max_bytes", 5242880)))
        self.bridge_log_backups = max(0, env_int("OUC_BRIDGE_LOG_BACKUPS",
                                                  int(disk.get("bridge_log_backups", 2))))
        self.bridge_log_redact = env_bool("OUC_BRIDGE_LOG_REDACT",
                                          bool(disk.get("bridge_log_redact", False)))

        if self.proxy_mode:
            # both are meaningless (and unsafe) without a TUN interface
            if self.kill_switch:
                self.kill_switch = False
                self.kill_switch_reason = "not applicable in proxy mode (no TUN)"
            if self.pin:
                self.pin = False

        self.probe_cmd = os.environ.get("OUC_PROBE_CMD")  # testing seam
        self.probe_url = os.environ.get("OUC_PROBE_URL", "https://api64.ipify.org")
        self.tun_iface = os.environ.get("OUC_TUN_IFACE", disk.get("tun_iface", "CloudflareWARP"))

        # paths that live under target_home
        self.opencode_log = os.environ.get("OUC_LOG_PATH") or os.path.join(
            self.target_home, ".local/share/opencode/log/opencode.log")

        # Who runs opencode. The proxy-compatible leak guard scopes egress to
        # this owner, so it has to be known before any rule is built.
        self.target_uid = self._resolve_id("uid", disk)
        self.target_gid = self._resolve_id("gid", disk)
        self.user_state_dir = _ustate

        # our own files
        self.state_file = os.path.join(self.state_dir, "state.json")
        self.state_lock = os.path.join(self.state_dir, "state.lock")
        self.rotation_lock = os.path.join(self.state_dir, "rotation.lock")
        self.managed_lock = os.path.join(self.state_dir, "managed-run.lock")
        self.pid_file = os.path.join(self.state_dir, "supervisor.pid")
        self.daemon_lock = os.path.join(self.state_dir, "supervisor.lock")
        # The single-instance lock lives outside the state dir on purpose: in a
        # container your state directory can disappear (rebuild, fresh image),
        # and a lock that disappears with it lets a second supervisor start.
        self.instance_lock = os.environ.get("OUC_INSTANCE_LOCK") or (
            "/run/opencode-unlimited.lock" if is_root and os.path.isdir("/run")
            else os.path.join(self.state_dir, "supervisor.lock"))
        self.supervisor_log = os.path.join(self.state_dir, "supervisor.log")
        self.hop_request = os.path.join(self.user_state_dir, "hop.request")
        self.hop_result = os.path.join(self.user_state_dir, "hop.result")
        # fallback channel for unprivileged users who cannot write into the
        # state dir (e.g. a root-owned ~/.local). Single-user machines only;
        # see SECURITY.md.
        self.hop_fallback_dir = (os.path.join(self.user_state_dir, "hop-fallback")
                                 if os.environ.get("OUC_USER_STATE_DIR")
                                 else "/tmp/opencode-unlimited")
        self.hop_fallback_request = os.path.join(self.hop_fallback_dir, "hop.request")
        self.hop_fallback_result = os.path.join(self.hop_fallback_dir, "hop.result")
        self.heartbeat = os.path.join(self.state_dir, "heartbeat")

    def _resolve_warp_mode(self, disk: dict) -> str:
        """warp (TUN) vs proxy (no TUN). Auto = trust reality, then override."""
        want = (os.environ.get("OUC_WARP_MODE") or disk.get("warp_mode") or "auto").lower()
        if want == "tun":          # documented name for a full tunnel
            want = "warp"
        if want in ("warp", "proxy"):
            return want
        # explicit "auto": a TUN device we can actually use means full mode
        if os.environ.get("CODESPACES", "").lower() in ("true", "1"):
            return "proxy"
        if os.geteuid() != 0:
            return "proxy"
        if not os.path.exists("/dev/net/tun"):
            return "proxy"
        if not (os.environ.get("OUC_IPTABLES") or which(
                "iptables", "/usr/sbin/iptables", "/sbin/iptables")):
            return "proxy"
        return "warp"

    def as_dict(self) -> dict:
        return {
            "version": VERSION,
            "mode": self.mode,
            "state_dir": self.state_dir,
            "target_home": self.target_home,
            "settle": self.settle,
            "cooldown": self.cooldown,
            "tick": self.tick,
            "egress_wait": self.egress_wait,
            "connect_wait": self.connect_wait,
            "reg_retries": self.reg_retries,
            "reg_backoff": self.reg_backoff,
            "rotation_timeout": self.rotation_timeout,
            "kill_switch": self.kill_switch,
            "kill_switch_reason": self.kill_switch_reason,
            "warp_bin": self.warp_bin,
            "iptables": self.iptables,
            "ip6tables": self.ip6tables,
            "opencode_bin": self.oc_bin,
            "opencode_log": self.opencode_log,
            "probe": self.probe_cmd or self.probe_url,
            "tun_iface": self.tun_iface,
            "warp_mode": self.warp_mode,
            "proxy_socks_port": self.proxy_socks_port,
            "proxy_http_port": self.proxy_http_port,
            "bridge_log": self.bridge_log,
            "bridge_log_max_bytes": self.bridge_log_max_bytes,
            "bridge_log_backups": self.bridge_log_backups,
            "bridge_log_redact": self.bridge_log_redact,
            "http_proxy": self.http_proxy,
            "pin": self.pin,
            "pin_hosts": self.pin_hosts,
            "hosts_file": self.hosts_file,
            "verify": self.verify,
            "test_model": self.test_model,
            "keys_attempts": self.keys_attempts,
            "rotation_mode": self.rotation_mode,
            "blacklist_ttl": self.blacklist_ttl,
            # backend ladder (v2.5.0)
            "backend_mode": self.backend_mode,
            "warp_fallback_threshold": self.warp_fallback_threshold,
            "psiphon_bin": self.psiphon_bin,
            "psiphon_socks_port": self.psiphon_socks_port,
            "psiphon_http_port": self.psiphon_http_port,
            "psiphon_regions": self.psiphon_regions,
            "psiphon_dir": self.psiphon_dir,
            "riseup_bin": self.riseup_bin,
            "riseup_mode": self.riseup_mode,
            "riseup_proxy_bin": self.riseup_proxy_bin,
            "riseup_tls_server_name": self.riseup_tls_server_name,
            "riseup_iface": self.riseup_iface,
            "riseup_socks_host": self.riseup_socks_host,
            "riseup_socks_port": self.riseup_socks_port,
            "riseup_http_port": self.riseup_http_port,
            "riseup_dir": self.riseup_dir,
            "riseup_gateway": self.riseup_gateway,
            "riseup_region": self.riseup_region,
            "riseup_eip_file": self.riseup_eip_file,
            "riseup_cert_file": self.riseup_cert_file,
            "riseup_ca_file": self.riseup_ca_file,
            "riseup_start_wait": self.riseup_start_wait,
            # long-run agent (2.4.0): 0 means "no limit"
            "min_rotate_gap": self.min_rotate_gap,
            "rotate_gap_jitter": self.rotate_gap_jitter,
            "max_hours": self.max_hours,
            "max_consec_fail": self.max_consec_fail,
            "max_walls": self.max_walls,
            "max_rotations": self.max_rotations,
            "max_rotate_per_hour": self.max_rotate_per_hour,
            "resume_max": self.resume_max,
            "stall_seconds": self.stall_seconds,
            "transport_retries": self.transport_retries,
            "transport_retry_delay": self.transport_retry_delay,
            "transport_diagnostic_model": self.transport_diagnostic_model,
            "transport_diagnostic_timeout": self.transport_diagnostic_timeout,
            "recycle_hours": self.recycle_hours,
            "recycle_turns": self.recycle_turns,
            "agent_root": self.agent_root,
            "agent_model": self.agent_model,
            "journal": self.journal_file,
            "run_status": self.run_status_file,
        }


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------

EMPTY_STATE = {
    "schema": 2,
    "offset": 0,
    "log_id": "",
    "tail_sig": "",
    "blacklist": [],
    "blacklist_ts": {},
    "hops": 0,
    "last_hop": 0,
    "last_wall": 0,
    "pending_wall": False,
    "pending_since": 0,
    "degraded": False,
    "current": "",
    "last_error": "",
    "last_hop_request": "",
    "updated": 0,
    # ---- backend ladder (v2.5.0): WARP primary, Psiphon fallback ----
    "active_backend": BACKEND_WARP,
    "active_socks_port": 0,
    "active_socks_host": "127.0.0.1",
    # Bumped only when the bridge's route really changed (a verified rotation
    # or a backend change). hops/current alone must never drain live tunnels:
    # an address refresh is not a route change.
    "route_generation": 0,
    "warp_fail_streak": 0,
    "fallback_activated_at": 0,
    "psiphon_region_index": 0,
    "psiphon_cycle_visited": [],
    "psiphon_cycle_count": 0,
    "psiphon_rotations": 0,
    "riseup_gateway": "",
    "riseup_gateway_ip": "",
    "riseup_gateway_port": "",
    "riseup_gateway_index": 0,
    "riseup_cycle_visited": [],
    "riseup_cycle_count": 0,
    "riseup_rotations": 0,
    "pin_lifted_for_backend": "",
}


_LOCK_REGISTRY: dict[str, list] = {}
_LOCK_REGISTRY_GUARD = threading.RLock()
_LOCK_THREAD_GATES: dict[str, object] = {}


def _reset_locks_after_fork() -> None:
    """The child must not inherit thread ownership or unlock the parent's flock."""
    global _LOCK_REGISTRY, _LOCK_REGISTRY_GUARD, _LOCK_THREAD_GATES
    for held in _LOCK_REGISTRY.values():
        try:
            held[0].close()  # close only; LOCK_UN would release the parent's flock
        except Exception:
            pass
    _LOCK_REGISTRY = {}
    _LOCK_THREAD_GATES = {}
    _LOCK_REGISTRY_GUARD = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_locks_after_fork)


class StateLockError(RuntimeError):
    """The state lock could not be opened (usually a permissions problem)."""


def state_writable(cfg: "Config") -> bool:
    """True when this user can actually write into the state directory.

    atomic_write_json() creates a temp file next to state.json and renames it,
    so directory write permission — not file ownership — is what matters.
    """
    try:
        fd, tmp = tempfile.mkstemp(dir=cfg.state_dir, prefix=".wtest-")
        os.close(fd)
        os.unlink(tmp)
        return True
    except OSError:
        return False


def require_state_write(cfg: "Config") -> bool:
    """Guard for the interactive commands; prints the fix instead of a traceback."""
    if state_writable(cfg):
        return True
    print(f"  \u2717 {cfg.state_dir} is not writable by this user "
          f"(uid {os.geteuid()}).\n"
          f"    `ouc run` / `ouc resume` must run as your own user, not as root.\n"
          f"    fix: sudo bash install.sh      (re-applies ownership of the state dir)\n"
          f"    then: ouc run -- \"your message\"", file=sys.stderr)
    return False


class StateLock:
    """flock-based mutex that is re-entrant *within this process*.

    flock() is per file descriptor, so a naive second acquisition inside an
    already-held critical section blocks forever — that is exactly the
    deadlock that froze the first supervisor build. Depth counting fixes it
    while still excluding other processes.
    """

    def __init__(self, path: str, blocking: bool = True, fix_mode: bool = True):
        self.fix_mode = fix_mode
        self.path = path
        self.blocking = blocking
        self.fh = None
        self.reentered = False

    def __enter__(self):
        # flock alone does not serialize sibling threads that use our registry:
        # reentrancy belongs to the *owning thread*, not the whole process.
        # Wait on the per-path RLock outside the registry guard so another
        # thread can release it. Only after that acquire the interprocess flock.
        with _LOCK_REGISTRY_GUARD:
            gate = _LOCK_THREAD_GATES.setdefault(self.path, threading.RLock())
        if not gate.acquire(blocking=self.blocking):
            raise BlockingIOError("lock held by another thread")
        self._thread_gate = gate
        try:
            with _LOCK_REGISTRY_GUARD:
                held = _LOCK_REGISTRY.get(self.path)
                if held is not None:
                    held[1] += 1
                    self.reentered = True
                    return self
            mkdirp(os.path.dirname(self.path) or ".")
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o666)
                try:
                    if self.fix_mode:
                        os.chmod(self.path, 0o666)
                except OSError:
                    pass
                fh = os.fdopen(fd, "a+")
            except PermissionError:
                raise StateLockError(
                    f"cannot open {self.path} — the state directory belongs to "
                    f"another user.  Re-run the installer as root "
                    f"(it re-applies ownership), or run this command with sudo.")
            except OSError as exc:
                raise StateLockError(f"cannot open {self.path}: {exc}")
            flags = fcntl.LOCK_EX if self.blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(fh.fileno(), flags)
            except OSError:
                fh.close()
                raise
            with _LOCK_REGISTRY_GUARD:
                _LOCK_REGISTRY[self.path] = [fh, 1]
            self.fh = fh
            return self
        except BaseException:
            gate.release()
            self._thread_gate = None
            raise

    def __exit__(self, *exc):
        try:
            with _LOCK_REGISTRY_GUARD:
                if self.reentered:
                    held = _LOCK_REGISTRY.get(self.path)
                    if held:
                        held[1] -= 1
                    return False
                held = _LOCK_REGISTRY.pop(self.path, None)
                if held:
                    try:
                        fcntl.flock(held[0].fileno(), fcntl.LOCK_UN)
                    except Exception:
                        pass
                    try:
                        held[0].close()
                    except Exception:
                        pass
            return False
        finally:
            if getattr(self, "_thread_gate", None) is not None:
                self._thread_gate.release()
                self._thread_gate = None


class State:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def load(self) -> dict:
        data = read_json(self.cfg.state_file, None)
        if not isinstance(data, dict):
            data = dict(EMPTY_STATE)
        for k, v in EMPTY_STATE.items():
            data.setdefault(k, v)
        if not isinstance(data.get("blacklist"), list):
            data["blacklist"] = []
        if not isinstance(data.get("blacklist_ts"), dict):
            data["blacklist_ts"] = {}
        return data

    def save(self, data: dict) -> None:
        data["updated"] = now()
        data["schema"] = 2
        atomic_write_json(self.cfg.state_file, data)

    def update(self, **kwargs) -> dict:
        with StateLock(self.cfg.state_lock):
            d = self.load()
            d.update(kwargs)
            self.save(d)
            return d


# --------------------------------------------------------------------------
# IPv6 block helpers
# --------------------------------------------------------------------------

HEX_RE = re.compile(r"^[0-9a-fA-F:]+$")


def sync_current(cfg: "Config", state, log=None, egress: str = "",
                 why: str = "") -> str:
    """Refresh the route only if no other process owns the rotation lease."""
    try:
        with StateLock(cfg.rotation_lock, blocking=False, fix_mode=False):
            return _sync_current_locked(cfg, state, log, egress, why)
    except (BlockingIOError, StateLockError):
        return (egress or "").strip()


def _sync_current_locked(cfg: "Config", state, log=None, egress: str = "",
                         why: str = "") -> str:
    """Keep state.json's `current` in step with the address WARP is really using.

    A rotation records the address it moved to — but WARP also changes the
    address on its own: a reconnect after a codespace restart, a key rotation
    done by hand, a tunnel re-established by `repair`. Without this the
    recorded block drifts away from the live egress and never catches up.
    Never fatal: a non-root `ouc status` may not be allowed to write state.
    """
    live = (egress or "").strip()
    if ":" not in live:
        try:
            live = (probe_egress(cfg) or "").strip()
        except Exception:
            return ""
    if ":" not in live:
        return ""
    try:
        data = state.load() if hasattr(state, "load") else dict(state or {})
    except Exception:
        return live
    old = (data.get("current") or "").strip()
    if old == live:
        return live
    data["current"] = live
    data["current_ts"] = now()
    data["current_source"] = why or "live egress"
    if old:
        data["last_drift"] = {"from": old, "to": live, "ts": now(),
                              "why": why or "live egress"}
    try:
        state.save(data) if hasattr(state, "save") else None
    except Exception:
        return live
    if log and old and norm64(old) != norm64(live):
        log(f"state: current address refreshed {old} -> {live} "
            f"({why or 'live egress'}) -- WARP moved without a rotation")
    elif log and old:
        log(f"state: current address refreshed {old} -> {live} "
            f"({why or 'live egress'})")
    return live


def norm64(addr: str) -> str:
    """/64-normalise an IPv6 address. Returns '' for anything unusable.

    This is the guard that keeps empty strings out of the blacklist.
    """
    if not addr:
        return ""
    addr = addr.strip()
    if not addr or not HEX_RE.match(addr):
        return ""
    if addr.count(":") == 3:
        # already a bare block ("2a09:bac5:b045:1caa") — the form we store in
        # the blacklist. Without this, stored blocks fail re-validation and
        # silently disappear on the next rotation.
        groups = addr.split(":")
        return addr if all(g and all(c in "0123456789abcdef" for c in g.lower())
                           for g in groups) else ""
    if addr.count(":") < 4:
        return ""
    parts = addr.split(":")
    if len(parts) < 4 or any(p == "" for p in parts[:4]):
        return ""
    block = ":".join(parts[:4])
    try:
        int(block.replace(":", ""), 16)
    except ValueError:
        return ""
    return block


def norm_block(addr: str) -> str:
    """One key space for both backends.

    The quota is keyed on the *source address the service sees*:

      * IPv6 (WARP)     -> the /64 prefix, because a whole /64 is one identity
      * IPv4 (Psiphon)  -> the single /32 address

    IPv6 keeps the bare four-group form that earlier versions already store
    ("2a09:bac1:76a0:830") so an existing state.json keeps working; IPv4 is
    stored as "74.208.85.35/32". `canonical_block` accepts either form back,
    which is what the blacklist reader uses.
    """
    if not addr:
        return ""
    raw = str(addr).strip()
    if not raw:
        return ""
    try:
        import ipaddress
        # A bare IPv6 block ("2a09:bac1:76a0:830") is not an address: append
        # the missing groups so it parses as the network it denotes.
        candidate = raw
        if candidate.count(":") == 3 and "/" not in candidate:
            candidate = candidate + "::"
        if candidate.count(":") == 3 and candidate.endswith("::"):
            candidate = candidate[:-2] + "::/64"
        net = ipaddress.ip_network(candidate, strict=False)
    except ValueError:
        return norm64(raw)          # last resort: the historical IPv6 path
    if net.version == 4:
        return str(ipaddress.ip_network(f"{net.network_address}/32"))
    # Unpadded lowercase hextets: "2a09:bac1:76a0:830", not "...:0830". The
    # unpadded form is what this controller has always stored, so an existing
    # blacklist keeps matching after the upgrade.
    return ":".join(format(int(g, 16), "x")
                    for g in net.network_address.exploded.split(":")[:4])


def canonical_block(value: str) -> str:
    """Canonicalise a value that may already be a stored blacklist entry."""
    return norm_block(value)


def block_is_ipv4(value: str) -> bool:
    return "." in (value or "") and ":" not in (value or "")


# --------------------------------------------------------------------------
# WARP + probe
# --------------------------------------------------------------------------

class Pinner:
    """Point opencode at the tunnel's IPv6 /64 by pinning DNS, not by blocking IPs.

    Why this exists (measured on 2026-11-08): opencode reaches its backend over
    IPv4 whenever an A record exists, even with a healthy WARP IPv6 tunnel, and
    the free-tier quota is keyed on the source IP the backend sees. Rotating the
    WARP /64 therefore does nothing while opencode keeps using IPv4 — and WARP's
    IPv4 egress comes from a handful of shared NAT addresses that burn out.

    Adding AAAA entries to /etc/hosts makes opencode's resolver return only IPv6,
    so its traffic leaves through the tunnel and each fresh /64 is a fresh quota
    bucket. No firewall rules, no effect on any other program.
    """

    def __init__(self, cfg: Config, log: Log, state: "State | None" = None):
        self.cfg = cfg
        self.log = log
        self.state = state

    # -- resolution --------------------------------------------------------
    def resolve_aaaa(self) -> list[str]:
        """Fresh AAAA records, asked over DoH so our own pin cannot feed back."""
        fixed = self._fixed_aaaa()
        if fixed is not None:
            return [a for a in fixed if ":" in a]
        out: list[str] = []
        for host in self.cfg.pin_hosts:
            got = self._doh_aaaa(host)
            if not got:
                got = self._system_aaaa(host)
            out.extend(got)
        # stable order, no duplicates
        seen, uniq = set(), []
        for a in out:
            if a and a not in seen and ":" in a:
                seen.add(a)
                uniq.append(a)
        return uniq

    def _fixed_aaaa(self) -> list[str] | None:
        """`OUC_PIN_AAAA=addr1,addr2` skips the lookup entirely.

        Useful on networks that block DNS-over-HTTPS, and for tests. Set but
        empty means "there is no IPv6 here", which must not fall back to a
        lookup that would succeed and write a pin the network cannot use.
        """
        if "OUC_PIN_AAAA" not in os.environ:
            return None
        raw = os.environ.get("OUC_PIN_AAAA", "").strip()
        return [a.strip() for a in raw.split(",") if a.strip()]

    def _doh_aaaa(self, host: str) -> list[str]:
        url = f"https://cloudflare-dns.com/dns-query?name={host}&type=AAAA"
        try:
            req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read().decode())
            return [a.get("data", "").strip() for a in data.get("Answer", [])
                    if a.get("type") == 28]
        except Exception:
            return []

    def _system_aaaa(self, host: str) -> list[str]:
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET6, socket.SOCK_STREAM)
        except OSError:
            return []
        return sorted({i[4][0] for i in infos})

    # -- /etc/hosts handling ----------------------------------------------
    def _read(self) -> str:
        try:
            with open(self.cfg.hosts_file, "r", errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""

    @staticmethod
    def _strip_block(text: str) -> str:
        lines, skip = [], False
        for line in text.splitlines(True):
            if line.strip().startswith(PIN_BEGIN):
                skip = True
                continue
            if line.strip().startswith(PIN_END):
                skip = False
                continue
            if not skip:
                lines.append(line)
        return "".join(lines)

    def current_block(self) -> str:
        text = self._read()
        if PIN_BEGIN not in text:
            return ""
        out, grab = [], False
        for line in text.splitlines():
            if line.strip().startswith(PIN_BEGIN):
                grab = True
                continue
            if line.strip().startswith(PIN_END):
                break
            if grab:
                out.append(line)
        return "\n".join(out)

    def status(self) -> dict:
        want = self.resolve_aaaa() if not self.current_block() else \
            [l.split()[0] for l in self.current_block().splitlines() if l.strip()]
        return {"enabled": self.cfg.pin, "installed": PIN_BEGIN in self._read(),
                "hosts_file": self.cfg.hosts_file, "hosts": self.cfg.pin_hosts,
                "addresses": want}

    # -- install / remove --------------------------------------------------
    def install(self, addresses: list[str] | None = None) -> bool:
        if self.cfg.proxy_mode or not self.cfg.pin:
            return False
        addrs = addresses or self.resolve_aaaa()
        if not addrs:
            self.log("pin: no IPv6 address for the opencode hosts — leaving DNS alone", "WARN")
            return False
        block = [PIN_BEGIN]
        for a in addrs:
            block.append(f"{a} {' '.join(self.cfg.pin_hosts)}")
        block.append(PIN_END)
        text = self._strip_block(self._read())
        if not text.endswith("\n"):
            text += "\n"
        new = text + "\n".join(block) + "\n"
        try:
            tmp = self.cfg.hosts_file + ".ouc-tmp"
            with open(tmp, "w") as fh:
                fh.write(new)
            os.replace(tmp, self.cfg.hosts_file)
        except OSError as exc:
            self.log(f"pin: cannot write {self.cfg.hosts_file}: {exc}", "ERROR")
            return False
        if self.state is not None:
            try:
                self.state.update(pin_addresses=addrs, pin_ts=now())
            except Exception:
                pass
        self.log(f"pinned {', '.join(self.cfg.pin_hosts)} to IPv6: {', '.join(addrs)}")
        return True

    def remove(self) -> bool:
        if self.cfg.proxy_mode:
            return False  # proxy lifecycle never edits the host's resolver
        text = self._read()
        if PIN_BEGIN not in text:
            return False
        try:
            tmp = self.cfg.hosts_file + ".ouc-tmp"
            with open(tmp, "w") as fh:
                fh.write(self._strip_block(text))
            os.replace(tmp, self.cfg.hosts_file)
        except OSError as exc:
            self.log(f"pin: cannot clean {self.cfg.hosts_file}: {exc}", "ERROR")
            return False
        self.log("pin removed — opencode resolves normally again")
        return True


def ipv6_egress(cfg: Config) -> str:
    """The tunnel's public /64, or '' when there is no IPv6 path at all."""
    env = dict(os.environ, OUC_PROBE_IPV6="1")
    if cfg.probe_cmd:
        try:
            p = subprocess.run([cfg.probe_cmd], capture_output=True, text=True,
                               timeout=15, env=env)
            vals = [l.strip() for l in (p.stdout or "").splitlines() if l.strip()]
            for v in vals:
                if norm64(v):
                    return v
        except Exception:
            pass
        return ""
    proxy = ["-x", cfg.http_proxy] if cfg.proxy_mode else []
    try:
        p = subprocess.run(["curl", "-s", "-6", *proxy, "-m", "10", cfg.probe_url],
                           capture_output=True, text=True, timeout=20, env=env)
        if cfg.proxy_mode:
            # the proxy itself decides the family; -6 only applies locally
            p = subprocess.run(["curl", "-s", *proxy, "-m", "10", cfg.probe_url],
                               capture_output=True, text=True, timeout=20, env=env)
        return (p.stdout or "").strip()
    except Exception:
        return ""


VERIFY_PROMPT = "Reply with exactly: OUC-VERIFY-OK"


def _demote(cfg: Config):
    """When the supervisor runs as root, verification must run as the owner.

    root's $HOME has no opencode state, and `opencode run` there simply hangs
    instead of failing — which burned 50 s per rotation in testing.
    """
    if os.geteuid() != 0:
        return None
    try:
        st = os.stat(cfg.target_home)
    except OSError:
        return None
    uid, gid = st.st_uid, st.st_gid
    if uid == 0:
        return None
    try:
        import pwd
        name = pwd.getpwuid(uid).pw_name
    except Exception:
        name = str(uid)

    def apply():
        try:
            os.setgroups([])
        except OSError:
            pass
        os.setgid(gid)
        os.setuid(uid)

    return apply, uid, name


def _new_wall_since(path: str, offset: int) -> tuple[bool, int]:
    """Has a quota-wall signature been appended since `offset`?"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return False, offset
    if size <= offset:
        return False, max(size, 0)
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read(min(size - offset, 1 << 20))
    except OSError:
        return False, offset
    hit = wall_from_chunk(chunk) is not None
    return hit, offset + len(chunk)


def _kill(proc: "subprocess.Popen") -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (OSError, ProcessLookupError):
            return
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            continue


def verify_request(cfg: Config, log: Log, *, model: str = "", cwd: str = "") -> dict:
    """Prove availability with a genuine, invocation-scoped OpenCode reply.

    Neither curl refusals, a changed IP, timeouts, nor an echoed prompt are
    evidence of available quota. Errors keep their actual taxonomy.
    """
    selected_model = model or cfg.test_model
    out = {"ran": False, "ok": False, "walled": False, "detail": "",
           "failure_class": "", "rc": None, "model": selected_model}
    if not (cfg.verify and cfg.oc_bin and os.access(cfg.oc_bin, os.X_OK)):
        out['detail'] = 'verification disabled or opencode not installed'
        return out
    cwd = os.path.realpath(cwd or getattr(cfg, 'verify_cwd', '') or os.getcwd())
    if cwd == '/' and os.path.isdir(cfg.target_home):
        cwd = cfg.target_home
    env = opencode_env(cfg, cwd)
    demoted = _demote(cfg)
    preexec = None
    if demoted:
        preexec, _uid, name = demoted
        env.update(HOME=cfg.target_home, USER=name, LOGNAME=name)
    follower = LogFollower(cfg, State(cfg), keys=('verify_offset', 'verify_log_id'))
    follower.skip_history()
    out['ran'] = True
    argv = opencode_run_argv(cfg, ['-m', selected_model, VERIFY_PROMPT])
    result = run_child(cfg, argv, env, follower, log, cwd=cwd,
                       deadline=min(time.monotonic()+cfg.verify_timeout,
                                    getattr(cfg, 'recovery_deadline', float('inf'))),
                       emit=False, preexec_fn=preexec)
    failure = result.get('failure')
    out['rc'] = result['rc']
    if failure:
        out['failure_class'] = failure['class']
        out['walled'] = failure['class'] == 'quota'
        out['detail'] = f"native {failure['class']} error: {failure['hit']}"
        return out
    if result.get('deadline_expired') or result.get('stalled'):
        out['failure_class'] = 'timeout'
        out['detail'] = f'no verified reply within {cfg.verify_timeout}s; quota cause unknown'
        return out
    text = result.get('text', '')
    marker = 'OUC-VERIFY-OK' in [line.strip() for line in text.splitlines()]
    completed = result.get('completed') or not opencode_is_v2(cfg)
    if result['rc'] == 0 and marker and completed:
        out['ok'] = True
        out['detail'] = 'opencode answered on the current block'
    else:
        out['failure_class'] = 'unknown'
        # Say what opencode actually said. "exit 1" alone has cost hours of
        # guessing at the wrong layer; the child's last words are the evidence.
        tail = [l.strip() for l in (result.get('text') or '').splitlines() if l.strip()]
        if not tail:
            # stderr carries the transport/provider complaint when stdout is empty
            tail = [l.strip() for l in
                    (result.get('chunk') or b'').decode('utf-8', 'replace').splitlines()
                    if l.strip()]
        out['detail'] = (f"opencode exit {result['rc']} without a completed "
                         f"exact-marker reply"
                         + (f": {tail[-1][:200]}" if tail else ""))
        out['tail'] = tail[-5:]
    return out


def _wall_count(path: str) -> int:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 2 * 1024 * 1024))
            chunk = fh.read()
        return sum(1 for line in chunk.splitlines() if wall_from_chunk(line))
    except OSError:
        return 0


class Warp:
    def __init__(self, cfg: Config, log: Log):
        self.cfg = cfg
        self.log = log

    def _run(self, *args, timeout: int = 25) -> tuple[int, str]:
        if not self.cfg.warp_bin:
            return 127, "warp-cli not found"
        cmds = ([self.cfg.warp_bin, "--accept-tos", *args], [self.cfg.warp_bin, *args])
        last = (1, "")
        for cmd in cmds:
            remaining = (getattr(self.cfg, 'recovery_deadline', float('inf'))-time.monotonic()
                         if hasattr(self.cfg, 'recovery_deadline') else float('inf'))
            if remaining <= 0:
                return 124, 'foreground recovery time budget expired'
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=min(timeout, remaining))
            except (OSError, subprocess.TimeoutExpired) as exc:
                last = (1, str(exc))
                continue
            out = (p.stdout or "") + (p.stderr or "")
            if p.returncode == 0:
                return 0, out.strip()
            last = (p.returncode, out.strip())
        return last

    def status(self) -> str:
        rc, out = self._run("status", timeout=10)
        return out

    def connected(self) -> bool:
        out = self.status()
        if not out:
            return False
        first = out.splitlines()[0]
        if "Connected" not in first:
            return False
        if self.cfg.proxy_mode:
            # proxy mode has no TUN interface to check; a listening SOCKS5 port
            # is the honest signal that the tunnel can actually carry traffic
            return port_open("127.0.0.1", self.cfg.proxy_socks_port)
        if os.environ.get("OUC_IGNORE_TUN_CHECK"):
            return True
        return tun_exists(self.cfg.tun_iface)

    def disconnect(self) -> None:
        self._run("disconnect", timeout=15)

    def registration_delete(self) -> None:
        self._run("registration", "delete", timeout=25)

    def registration_new(self) -> tuple[bool, str]:
        rc, out = self._run("registration", "new", timeout=30)
        return rc == 0 and "error" not in out.lower(), out

    def rotate_keys(self) -> tuple[bool, str]:
        """New WireGuard key pair, same registration.

        Measured: this yields a new public /64 in 2-4 s, versus ~17 s for
        delete+register, and it moves the address the backend sees.
        """
        rc, out = self._run("tunnel", "rotate-keys", timeout=25)
        return rc == 0, out

    def mode_warp(self) -> None:
        """Put WARP in the mode this deployment needs (never the wrong one)."""
        if self.cfg.proxy_mode:
            self._run("mode", "proxy", timeout=15)
            self._run("proxy", "port", str(self.cfg.proxy_socks_port), timeout=15)
            return
        self._run("mode", "warp", timeout=15)

    def connect(self) -> None:
        self._run("connect", timeout=20)


def port_owner(port: int) -> tuple:
    """(pid, cmdline) of the process listening on a local TCP port, or (0, "").

    `port_open()` only proves *someone* is listening. A squatter on the SOCKS
    or bridge port would otherwise be indistinguishable from our own daemon,
    and traffic would be routed into a black hole (or an attacker). This reads
    the socket inode out of /proc/net/tcp{,6} and matches it against /proc/*/fd.
    """
    # Only sockets that answer on loopback matter: something bound to another
    # interface (a container bridge, a port-forwarder) does not occupy
    # 127.0.0.1:<port> and must not be reported as a squatter.
    LOOPBACK_V4 = {"0100007F", "00000000"}          # 127.0.0.1, 0.0.0.0
    LOOPBACK_V6 = {"00000000000000000000000000000000",
                   "00000000000000000000000001000000",  # ::
                   "0000000000000000FFFF00000100007F"}  # ::ffff:127.0.0.1
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        loopback = LOOPBACK_V6 if table.endswith("tcp6") else LOOPBACK_V4
        try:
            with open(table) as fh:
                next(fh, None)
                for line in fh:
                    f = line.split()
                    if len(f) < 10 or f[3] != "0A":       # 0A = LISTEN
                        continue
                    try:
                        addr, _, port_hex = f[1].rpartition(":")
                        if int(port_hex, 16) != port or addr.upper() not in loopback:
                            continue
                        inodes.add(f[9])
                    except (IndexError, ValueError):
                        continue
        except OSError:
            continue
    if not inodes:
        return 0, ""
    targets = {f"socket:[{i}]" for i in inodes}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    if os.readlink(f"/proc/{pid}/fd/{fd}") in targets:
                        return int(pid), pid_cmdline(int(pid))
                except OSError:
                    continue
        except OSError:
            continue
    return 0, ""


def pid_cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        return ""


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def tun_exists(name: str) -> bool:
    try:
        return os.path.exists(f"/sys/class/net/{name}")
    except OSError:
        return False



# --------------------------------------------------------------------------
# proxy mode: SOCKS5 -> HTTP CONNECT bridge
# --------------------------------------------------------------------------

def _socks5_connect(socks_host: str, socks_port: int, host: str, port: int,
                    timeout: float = 20):
    """Minimal SOCKS5 CONNECT (no auth, remote DNS)."""
    sock = socket.create_connection((socks_host, socks_port), timeout=timeout)
    sock.sendall(b"\x05\x01\x00")
    if sock.recv(2) != b"\x05\x00":
        raise OSError("socks5 greeting refused")
    try:
        socket.inet_pton(socket.AF_INET, host)
        addr = b"\x01" + socket.inet_aton(host)
    except OSError:
        try:
            socket.inet_pton(socket.AF_INET6, host)
            addr = b"\x04" + socket.inet_pton(socket.AF_INET6, host)
        except OSError:
            raw = host.encode()[:255]
            addr = b"\x03" + bytes([len(raw)]) + raw
    sock.sendall(b"\x05\x01\x00" + addr + struct.pack("!H", port))
    rep = sock.recv(4)
    if len(rep) < 2 or rep[1] != 0:
        raise OSError("socks5 connect refused: %r" % (rep,))
    atyp = rep[3]
    if atyp == 1:
        sock.recv(6)
    elif atyp == 4:
        sock.recv(18)
    else:
        n = sock.recv(1)
        sock.recv((n[0] if n else 0) + 2)
    # create_connection's timeout bounds the SOCKS handshake, not an entire
    # provider stream. Keeping 20s here made a long model think/pause close
    # both directions as ECONNRESET. Managed call deadlines/stall detection
    # remain the owners of task liveness and cancellation.
    sock.settimeout(None)
    return sock


def _pump(a, b, on_bytes=None) -> None:
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
            if on_bytes:
                on_bytes(len(data))
    except OSError:
        pass
    finally:
        for x in (a, b):
            try:
                x.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _state_dir_default() -> str:
    return os.environ.get("OUC_STATE_DIR") or DEFAULT_STATE_DIR


def bridge_upstream(static: str, cache: "dict | None" = None) -> str:
    """Resolve the SOCKS5 upstream for the next connection.

    In auto mode the active backend can change *during* a run — WARP is
    exhausted, Psiphon takes over — and opencode must never have to be
    restarted with a different HTTPS_PROXY. So the bridge asks state.json which
    SOCKS port is live right now, with a one-second cache so a busy connection
    storm does not re-read the file for every socket.
    """
    cache = cache if cache is not None else {}
    stamp = time.monotonic()
    if cache.get("checked") and stamp - cache["checked"] < 1.0 and cache.get("upstream"):
        return cache["upstream"]
    upstream = (static or "").strip()
    port = 0
    try:
        with open(os.path.join(_state_dir_default(), "state.json")) as fh:
            port = int((json.load(fh) or {}).get("active_socks_port") or 0)
    except (OSError, ValueError, TypeError):
        port = 0
    if port:
        upstream = f"127.0.0.1:{port}"
    if not upstream:
        upstream = f"127.0.0.1:{os.environ.get('OUC_PROXY_SOCKS_PORT') or 40000}"
    cache["upstream"] = upstream
    cache["checked"] = stamp
    return upstream


class BridgeTelemetry:
    """Best-effort, thread-serialized JSONL metadata with bounded retention."""

    def __init__(self, path: str, max_bytes: int, backups: int, redact: bool, log=None):
        self.path, self.max_bytes, self.backups = path, max_bytes, max(0, backups)
        self.redact, self.log = redact, log
        self.lock = threading.Lock()

    @staticmethod
    def _open(path: str, flags: int) -> int:
        fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("telemetry path is not a regular file")
            os.fchmod(fd, 0o600)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _rotate(self) -> None:
        # Every source is opened without following links and made private before
        # rename. Replacement is atomic per file; no unrelated path is traversed.
        for i in range(self.backups - 1, 0, -1):
            source = f"{self.path}.{i}"
            try:
                fd = self._open(source, os.O_WRONLY)
            except FileNotFoundError:
                continue
            os.close(fd)
            os.replace(source, f"{self.path}.{i + 1}")
        if self.backups:
            os.replace(self.path, self.path + ".1")
        else:
            os.unlink(self.path)

    def emit(self, event: str, **fields) -> None:
        try:
            record = dict(event=event, timestamp=time.time(), **fields)
            if self.redact and record.get("target_host"):
                record["target_host"] = "sha256:" + hashlib.sha256(
                    str(record["target_host"]).encode("utf-8")).hexdigest()
            line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
            if self.max_bytes > 0 and len(line) > self.max_bytes:
                return  # a single oversized record cannot fit without breaking the bound
            with self.lock:
                fd = self._open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
                try:
                    size = os.fstat(fd).st_size
                    if self.max_bytes > 0 and size and size + len(line) > self.max_bytes:
                        os.close(fd)
                        fd = -1
                        self._rotate()
                        fd = self._open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
                        size = 0
                    try:
                        written = 0
                        while written < len(line):
                            n = os.write(fd, line[written:])
                            if not n:
                                raise OSError("short telemetry write")
                            written += n
                    except OSError:
                        # Avoid leaving a partial JSONL record after ENOSPC.
                        try: os.ftruncate(fd, size)
                        except OSError: pass
                        raise
                finally:
                    if fd >= 0:
                        os.close(fd)
        except (OSError, ValueError, TypeError) as exc:
            # Telemetry must never take down the relay, including when the
            # controller's regular diagnostic log is also unwritable.
            try:
                if self.log:
                    self.log(f"bridge: telemetry write failed: {exc}", "WARN")
            except Exception:
                pass


def run_bridge(listen: str, socks: str, log: "Log | None" = None,
               dynamic: bool = False, cfg: "Config | None" = None) -> int:
    """HTTP CONNECT proxy in front of whichever SOCKS5 backend is active.

    opencode's fetch() understands HTTP proxies and rejects socks5:// outright
    ("UnsupportedProxyProtocol"), so this is the adapter that makes proxy mode
    usable by opencode. No dependencies, no root, binds to loopback only.

    Dynamic CONNECT tunnels are tagged with the route observed at dial time.
    A watcher shuts down tunnels with an obsolete tag when state changes;
    clients must reconnect, and an in-flight request can be interrupted.
    Backend and port can change before a candidate has been verified, while
    hops and current are updated on a successful rotation. Static tunnels are
    not monitored. This mechanism cannot guarantee that an HTTP client retries.
    """
    lh, lp = listen.rsplit(":", 1)
    dynamic = dynamic or not (socks or "").strip()
    sh = sp = ""
    if not dynamic:
        sh, sp = socks.rsplit(":", 1)
    # Keep route observations and tunnel registration serialized.  A changed
    # inode matters too: State writes by atomic rename, and mtimes alone can
    # collide on filesystems with coarse timestamp resolution.
    route_lock = threading.RLock()
    observed = {"signature": None, "epoch": None}
    clients = {}  # client socket -> lifecycle record
    cfg = cfg or Config()
    telemetry = BridgeTelemetry(cfg.bridge_log, cfg.bridge_log_max_bytes,
                                cfg.bridge_log_backups, cfg.bridge_log_redact, log)
    emit = telemetry.emit
    state_path = os.path.join(_state_dir_default(), "state.json")
    default_port = int(os.environ.get("OUC_PROXY_SOCKS_PORT") or 40000)

    def route():
        """Read on change; retain last known route on a transient read error.

        Caller holds route_lock.  The inode/size/mtime signature avoids a
        periodic JSON parse while detecting the atomic renames used by State.

        The epoch is (route_generation, backend, host, port). A rotation bumps
        route_generation; a mere hops/current refresh does not, because the
        upstream did not move. Including hops here used to drain every in-flight
        tunnel after any successful rotation even when the SOCKS port stayed the
        same, which made opencode retry requests that were still healthy.
        """
        try:
            stat = os.stat(state_path)
            signature = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if signature != observed["signature"]:
                with open(state_path) as fh:
                    st = json.load(fh)
                port = int(st.get("active_socks_port") or default_port)
                host = str(st.get("active_socks_host") or "127.0.0.1")
                generation = int(st.get("route_generation") or 0)
                epoch = (generation, st.get("active_backend") or "warp",
                         host, port)
                if log and (observed["epoch"] is None or observed["epoch"][1:] != epoch[1:]):
                    log(f"bridge: upstream now socks5://{host}:{port}")
                observed.update(signature=signature, epoch=epoch)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return observed["epoch"] or (0, "warp", "127.0.0.1", default_port)

    def reconcile():
        """Shut down only tunnels tagged with an obsolete route."""
        with route_lock:
            epoch = route()
            stale = [(client, rec) for client, rec in clients.items()
                     if rec["epoch"] != epoch]
            for client, rec in stale:
                rec["drained"] = True
                emit("epoch_drain", client_addr=rec["client_addr"],
                     target_host=rec["target_host"],
                     socks_port=rec["socks_port"], old_epoch=rec["epoch"],
                     new_epoch=epoch, drained=True)
                for sock in (client, rec["upstream"]):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                clients.pop(client, None)
            if stale and log:
                log(f"bridge: drained {len(stale)} stale route connection(s)")
            return epoch

    def watcher():
        while True:
            time.sleep(0.2)
            reconcile()

    def handle(conn):
        upstream = None
        registered = False
        rec = None
        addr = conn.getpeername()
        client_addr = f"{addr[0]}:{addr[1]}"
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
                if len(head) > 65536:
                    return
            line = head.split(b"\r\n", 1)[0].decode(errors="replace")
            parts = line.split(" ")
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                conn.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return
            host, _, port = parts[1].rpartition(":")
            if dynamic:
                # Dial without holding the registry lock (a SOCKS handshake can
                # take seconds). Recheck before registration so a route change
                # during the handshake never admits an old-route connection.
                epoch = reconcile()
                upstream = _socks5_connect(epoch[2], epoch[3],
                                           host.strip("[]"), int(port))
                with route_lock:
                    if route() != epoch:
                        raise OSError("route changed during SOCKS handshake")
                    rec = {"upstream": upstream, "epoch": epoch,
                           "client_addr": client_addr, "socks_port": epoch[3],
                           "target_host": host.strip("[]"), "drained": False,
                           "bytes_up": 0, "bytes_down": 0}
                    clients[conn] = rec
                    registered = True
                    emit("connect", client_addr=client_addr, target_host=rec["target_host"],
                         socks_port=rec["socks_port"], epoch=epoch)
            else:
                upstream = _socks5_connect(sh, int(sp), host.strip("[]"), int(port))
                rec = {"epoch": None, "client_addr": client_addr,
                       "socks_port": int(sp), "target_host": host.strip("[]"),
                       "drained": False, "bytes_up": 0, "bytes_down": 0}
                emit("connect", client_addr=client_addr, target_host=rec["target_host"],
                     socks_port=rec["socks_port"], epoch=None)
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            def count(key, n):
                rec[key] += n  # exactly one pump thread owns each counter
            down = threading.Thread(target=_pump, args=(upstream, conn,
                                    lambda n: count("bytes_down", n)), daemon=True)
            down.start()
            _pump(conn, upstream, lambda n: count("bytes_up", n))
            down.join()
        except Exception as exc:
            try:
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            except OSError:
                pass
            if log:
                log(f"bridge: {exc}", "WARN")
        finally:
            if registered:
                with route_lock:
                    clients.pop(conn, None)
            if rec is not None:
                emit("close", client_addr=rec["client_addr"], socks_port=rec["socks_port"],
                     target_host=rec["target_host"], epoch=rec["epoch"], bytes_up=rec["bytes_up"],
                     bytes_down=rec["bytes_down"], drained=rec["drained"])
            for sock in (conn, upstream):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((lh, int(lp)))
    except OSError as exc:
        if log:
            log(f"bridge: cannot bind {listen}: {exc}", "ERROR")
        return 1
    srv.listen(64)
    if log:
        log(f"bridge listening on http://{listen} -> "
            + (f"socks5://{socks}" if not dynamic
               else "socks5://<state.json active_socks_port>"))
    if dynamic:
        threading.Thread(target=watcher, daemon=True).start()
    while True:
        try:
            conn, _ = srv.accept()
        except OSError:
            continue
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


class Bridge:
    """Keeps the HTTP->SOCKS5 bridge alive as a child process.

    It is deliberately a separate process: the supervisor restarts it, so a
    crash in a proxy thread can never take the quota watcher down with it.
    """

    def __init__(self, cfg: Config, log: Log):
        self.cfg = cfg
        self.log = log

    def alive(self) -> bool:
        """True only when *our* bridge owns the port.

        A bare port check would accept a squatter and route every request into
        it. If the port is busy but the process is not ours, say so loudly and
        let `start()` refuse rather than lie.
        """
        if not port_open("127.0.0.1", self.cfg.proxy_http_port):
            return False
        pid = read_pidfile(self.cfg.bridge_pid_file)
        if pid and pid_alive(pid) and "bridge" in pid_cmdline(pid):
            return True
        owner, cmd = port_owner(self.cfg.proxy_http_port)
        if owner and "bridge" in cmd:
            # our bridge, started by someone else (e.g. a previous supervisor)
            return True
        return False

    def in_use_by_foreign(self) -> tuple:
        """(pid, cmdline) when the bridge port is held by something not ours."""
        owner, cmd = port_owner(self.cfg.proxy_http_port)
        if owner and "bridge" not in cmd:
            return owner, cmd
        return 0, ""

    def ensure(self, needed: "bool | None" = None) -> None:
        """Keep the bridge up when something needs it.

        `needed` defaults to "proxy mode", but a tunnel-mode deployment whose
        ladder has escalated to Psiphon needs the bridge just as much: Psiphon
        only speaks SOCKS5 and opencode only speaks HTTP proxy.
        """
        if needed is None:
            needed = self.cfg.proxy_mode
        if not needed:
            return
        if self.alive():
            return
        self.start()

    def start(self) -> bool:
        # A bridge on an ephemeral port is a bridge nobody can find: it answers
        # nothing, cannot be stopped by port, and shows up later as an orphan.
        # Refusing is the only honest outcome.
        if int(self.cfg.proxy_http_port or 0) <= 0:
            self.log("bridge: no listen port configured (proxy_http_port is 0) — "
                     "refusing to start a listener nothing can reach", "ERROR")
            return False
        owner, cmd = self.in_use_by_foreign()
        if owner:
            self.log(f"bridge: port {self.cfg.proxy_http_port} is held by pid {owner} "
                     f"({cmd[:80]!r}) — refusing to route through an unowned "
                     f"listener", "SECURITY")
            return False
        script = os.path.abspath(__file__)
        cmd = [sys.executable, script, "bridge",
               "--listen", f"127.0.0.1:{self.cfg.proxy_http_port}",
               "--dynamic"]
        env = dict(os.environ, OUC_STATE_DIR=self.cfg.state_dir,
                   OUC_WARP_MODE="proxy",
                   OUC_PROXY_SOCKS_PORT=str(self.cfg.proxy_socks_port))
        try:
            with open(os.path.join(self.cfg.state_dir, "bridge.log"), "a") as sink:
                proc = subprocess.Popen(cmd, stdout=sink, stderr=sink,
                                        stdin=subprocess.DEVNULL, env=env,
                                        start_new_session=True)
            mkdirp(self.cfg.state_dir)
            with open(self.cfg.bridge_pid_file, "w") as fh:
                fh.write(str(proc.pid))
        except Exception as exc:
            self.log(f"bridge: could not start: {exc}", "ERROR")
            return False
        for _ in range(20):
            time.sleep(0.25)
            if self.alive():
                self.log(f"bridge up on http://127.0.0.1:{self.cfg.proxy_http_port} "
                         f"-> socks5://127.0.0.1:{self.cfg.proxy_socks_port}")
                return True
        self.log("bridge: started but not accepting connections", "WARN")
        return False

    def _proc_bridge_pids(self) -> list:
        """Bridge PIDs found by scanning /proc, without trusting the pidfile.

        The bridge is started with start_new_session=True so that a crash in a
        proxy thread cannot take the supervisor down. The same property means it
        outlives a supervisor that was killed instead of shut down. If the
        pidfile is also gone — uninstall deletes the state dir that holds it —
        reading the pidfile alone can never find the orphan, and it keeps the
        HTTP port bound forever. Scan the process table instead.
        """
        found = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return found
        needle = f"127.0.0.1:{self.cfg.proxy_http_port}"
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == os.getpid():
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            if not raw:
                continue          # kernel thread, or already gone
            argv = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
            joined = " ".join(argv)
            # require all three: our program, the bridge subcommand, our port
            if "ouc" in joined and "bridge" in argv and needle in joined:
                found.append(pid)
        return found

    def stop(self) -> None:
        """Stop the bridge whether or not the pidfile still describes it."""
        pids = []
        pid = read_pidfile(self.cfg.bridge_pid_file)
        if pid and pid_alive(pid):
            pids.append(pid)
        for extra in self._proc_bridge_pids():
            if extra not in pids:
                pids.append(extra)

        for p in pids:
            try:
                os.kill(p, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.time() + 5
        while pids and time.time() < deadline:
            if not any(pid_alive(p) for p in pids):
                break
            time.sleep(0.1)
        for p in pids:
            if pid_alive(p):
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass
        try:
            os.unlink(self.cfg.bridge_pid_file)
        except OSError:
            pass


def cmd_bridge(args, cfg: Config, log: Log) -> int:
    """Proxy mode's adapter: HTTP CONNECT in, whichever SOCKS5 backend is live.

    With no explicit --socks (or --dynamic) the upstream is re-read from
    state.json per connection, so a fallback from WARP to Psiphon never
    requires restarting opencode with a different HTTPS_PROXY.
    """
    listen = args.listen or f"127.0.0.1:{cfg.proxy_http_port}"
    # Port 0 means "kernel, pick one" — and then nothing can find the bridge,
    # stop it by port, or attribute it later. Refuse instead of serving a
    # listener nobody can reach.
    port = listen.rsplit(":", 1)[-1]
    if port.strip() in ("", "0"):
        log("bridge: refusing to listen on port 0 (proxy_http_port is 0) — a "
            "bridge on an ephemeral port answers nothing and cannot be found "
            "again", "ERROR")
        print("bridge: proxy_http_port is 0 — set a real port", file=sys.stderr)
        return 2
    socks = getattr(args, "socks", "") or ""
    dynamic = bool(getattr(args, "dynamic", False)) or not socks
    return run_bridge(listen, socks, log, dynamic=dynamic, cfg=cfg)


def probe_egress(cfg: Config, proxy_url: str = "", strict: bool = False) -> str:
    """Return the address the outside world sees (usually the WARP IPv6).

    `proxy_url` asks for the probe to go *through* that proxy, which is what a
    fallback check needs: in tunnel mode this function otherwise tests the
    host's own route, so a Psiphon rotation was comparing the host against
    itself and refusing itself as a leak. Measured live, twice: all regions
    "matched the host" — first WARP's IPv6, then the bare IPv4 once WARP was
    down. With `strict`, a probe that cannot use the proxy returns nothing
    instead of quietly answering from the direct path, because a leak check
    that can fall back to the leaking path is not a leak check.
    """
    if cfg.probe_cmd:
        try:
            p = subprocess.run(cfg.probe_cmd, shell=True, capture_output=True,
                               text=True, timeout=15)
            return (p.stdout or "").strip()
        except Exception:
            return ""
    if not proxy_url and not cfg.proxy_mode:
        # In tunnel mode a non-WARP backend carries traffic through the bridge,
        # not the host route. Without this, `status` (and the next rotation's
        # "old" measurement) reported the host's own address while the fallback
        # was working, which looks like a leak and overwrites `current` with the
        # wrong address.
        try:
            st = State(cfg).load()
            if st.get("active_backend") in (BACKEND_PSIPHON, BACKEND_RISEUP):
                proxy_url = cfg.http_proxy
        except Exception:
            pass
    if proxy_url:
        proxy = ["-x", proxy_url]
    else:
        proxy = ["-x", cfg.http_proxy] if cfg.proxy_mode else []
    try:
        p = subprocess.run(["curl", "-s", "-m", "8", *proxy, cfg.probe_url],
                           capture_output=True, text=True, timeout=15)
        if p.returncode == 0:
            return (p.stdout or "").strip()
    except Exception:
        pass
    if strict:
        return ""
    # stdlib fallback
    try:
        import urllib.request
        if proxy_url or cfg.proxy_mode:
            handler = urllib.request.ProxyHandler(
                {"http": proxy_url or cfg.http_proxy,
                 "https": proxy_url or cfg.http_proxy})
            opener = urllib.request.build_opener(handler)
            with opener.open(cfg.probe_url, timeout=10) as r:
                return r.read().decode().strip()
        with urllib.request.urlopen(cfg.probe_url, timeout=8) as r:
            return r.read().decode().strip()
    except Exception:
        return ""


# --------------------------------------------------------------------------
# firewall (leak guard)
# --------------------------------------------------------------------------

CHAIN = "OUC_LEAKGUARD"

# Two guard dialects, because the two backends leak differently.
#   tunnel: WARP owns a TUN device; allow that device, drop everything else.
#   proxy : Psiphon is a userspace SOCKS5 process dialling out over the host's
#           own interface. A TUN-shaped guard would drop its sockets and
#           deadlock the fallback, so the guard is scoped by *owner* instead:
#           the account that runs opencode may reach loopback (the bridge) and
#           DNS, and nothing else. The daemon and the tunnel keep working.
GUARD_TUNNEL = "tunnel"
GUARD_PROXY = "proxy"
GUARD_RISEUP = "riseup"
GUARD_OFF = "off"


class Firewall:
    """The kill-switch.

    Design rule learned the hard way: the guard must never be able to block its
    own repair. Every repair therefore *lifts* the jump rules first, and the
    rules are only re-installed once the tunnel is verified up. If the repair
    fails we stay lifted (degraded) — the machine keeps working, and we say so.
    """

    def __init__(self, cfg: Config, log: Log, state: "State | None" = None):
        self.cfg = cfg
        self.log = log
        self.state = state

    def _record(self, installed: bool) -> None:
        """Persist what we did, so an unprivileged `status` can tell the truth."""
        if self.state is None:
            return
        try:
            self.state.update(guard_installed=installed)
        except Exception:
            pass

    # -- availability ------------------------------------------------------
    def available(self) -> tuple[bool, str]:
        if self.cfg.proxy_mode:
            return False, "proxy mode does not manage a firewall"
        if not self.cfg.kill_switch:
            return False, self.cfg.kill_switch_reason
        if not self.cfg.iptables or not self.cfg.ip6tables:
            return False, "iptables/ip6tables not found"
        if not os.path.exists("/dev/net/tun") and not env_bool("OUC_IGNORE_TUN_CHECK"):
            return False, "/dev/net/tun missing"
        return True, "ok"

    def _ipt(self, v6: bool, *args, timeout: int = 10) -> tuple[int, str]:
        # Includes shutdown/rescue/teardown, not only install/installed(). A
        # proxy-mode process must never even execute a firewall binary.
        if self.cfg.proxy_mode:
            return 1, "not applicable in proxy mode"
        exe = self.cfg.ip6tables if v6 else self.cfg.iptables
        if not exe:
            return 127, "missing"
        try:
            p = subprocess.run([exe, *args], capture_output=True, text=True,
                               timeout=timeout)
            return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
        except Exception as exc:
            return 1, str(exc)

    def owner_rules_available(self) -> bool:
        """Owner-scoped matching needs a known non-root uid and root to install it."""
        return bool(self.cfg.target_uid) and os.geteuid() == 0

    def effective_mode(self, mode: str) -> tuple:
        """(mode, why) after refusing modes we cannot actually enforce."""
        if mode != GUARD_PROXY:
            return mode, ""
        if not self.cfg.target_uid:
            return GUARD_OFF, ("the account opencode runs as is unknown, so egress "
                               "cannot be scoped safely")
        if os.geteuid() != 0:
            return GUARD_OFF, "owner-scoped rules need root"
        return GUARD_PROXY, ""

    def _riseup_endpoint(self) -> tuple[str, str]:
        """(ip, port) of the live OpenVPN gateway, for the guard's allow rule."""
        ip, port = "", ""
        if self.state is not None:
            try:
                st = self.state.load()
                ip = str(st.get("riseup_gateway_ip") or "")
                port = str(st.get("riseup_gateway_port") or "")
            except Exception:
                pass
        return ip, port

    def _rules_v4(self, mode: str = GUARD_TUNNEL) -> list[list[str]]:
        iface = self.cfg.riseup_iface if mode == GUARD_RISEUP else self.cfg.tun_iface
        if mode == GUARD_PROXY:
            uid = str(self.cfg.target_uid)
            return [
                ["-A", CHAIN, "-o", "lo", "-j", "ACCEPT"],
                ["-A", CHAIN, "-m", "state", "--state", "ESTABLISHED,RELATED", "-j", "ACCEPT"],
                ["-A", CHAIN, "-d", "10.0.0.0/8", "-j", "ACCEPT"],
                ["-A", CHAIN, "-d", "172.16.0.0/12", "-j", "ACCEPT"],
                ["-A", CHAIN, "-d", "192.168.0.0/16", "-j", "ACCEPT"],
                # WARP endpoints stay reachable so the ladder can go back
                ["-A", CHAIN, "-d", "162.159.0.0/16", "-j", "ACCEPT"],
                ["-A", CHAIN, "-d", "188.114.0.0/16", "-j", "ACCEPT"],
                # DNS for the managed user only (the proxy resolves names for it)
                ["-A", CHAIN, "-m", "owner", "--uid-owner", uid,
                 "-p", "udp", "--dport", "53", "-j", "ACCEPT"],
                ["-A", CHAIN, "-m", "owner", "--uid-owner", uid,
                 "-p", "tcp", "--dport", "53", "-j", "ACCEPT"],
                # the managed user reaches the internet only through the bridge
                ["-A", CHAIN, "-m", "owner", "--uid-owner", uid, "-j", "DROP"],
            ]
        if mode == GUARD_RISEUP:
            gw_ip, gw_port = self._riseup_endpoint()
            rules = [
                ["-A", CHAIN, "-o", "lo", "-j", "ACCEPT"],
                ["-A", CHAIN, "-m", "state", "--state", "ESTABLISHED,RELATED", "-j", "ACCEPT"],
                ["-A", CHAIN, "-d", "10.0.0.0/8", "-j", "ACCEPT"],
                ["-A", CHAIN, "-d", "172.16.0.0/12", "-j", "ACCEPT"],
                ["-A", CHAIN, "-d", "192.168.0.0/16", "-j", "ACCEPT"],
                # the OpenVPN control channel must stay reachable on the host's
                # own interface; the data path leaves through the Riseup tun.
                ["-A", CHAIN, "-o", iface, "-j", "ACCEPT"],
            ]
            if gw_ip:
                rule = ["-A", CHAIN, "-d", gw_ip]
                if gw_port:
                    rule += ["-p", "tcp", "--dport", gw_port]
                rules.append(rule + ["-j", "ACCEPT"])
            rules.append(["-A", CHAIN, "-j", "DROP"])
            return rules
        return [
            ["-A", CHAIN, "-o", "lo", "-j", "ACCEPT"],
            ["-A", CHAIN, "-m", "state", "--state", "ESTABLISHED,RELATED", "-j", "ACCEPT"],
            ["-A", CHAIN, "-d", "10.0.0.0/8", "-j", "ACCEPT"],
            ["-A", CHAIN, "-d", "172.16.0.0/12", "-j", "ACCEPT"],
            ["-A", CHAIN, "-d", "192.168.0.0/16", "-j", "ACCEPT"],
            # Cloudflare WARP tunnel endpoints (needed to keep/repair the tunnel)
            ["-A", CHAIN, "-d", "162.159.0.0/16", "-j", "ACCEPT"],
            ["-A", CHAIN, "-d", "188.114.0.0/16", "-j", "ACCEPT"],
            ["-A", CHAIN, "-o", iface, "-j", "ACCEPT"],
            ["-A", CHAIN, "-j", "DROP"],
        ]

    def _rules_v6(self, mode: str = GUARD_TUNNEL) -> list[list[str]]:
        iface = self.cfg.riseup_iface if mode == GUARD_RISEUP else self.cfg.tun_iface
        if mode == GUARD_PROXY:
            # Psiphon is IPv4-only, so the managed user gets no IPv6 egress at
            # all; the WARP /32 stays reachable for the return trip.
            return [
                ["-A", CHAIN, "-o", "lo", "-j", "ACCEPT"],
                ["-A", CHAIN, "-m", "state", "--state", "ESTABLISHED,RELATED", "-j", "ACCEPT"],
                ["-A", CHAIN, "-d", "fe80::/10", "-j", "ACCEPT"],
                ["-A", CHAIN, "-d", "2606:4700::/32", "-j", "ACCEPT"],
                ["-A", CHAIN, "-m", "owner", "--uid-owner", str(self.cfg.target_uid),
                 "-j", "DROP"],
            ]
        return [
            ["-A", CHAIN, "-o", "lo", "-j", "ACCEPT"],
            ["-A", CHAIN, "-m", "state", "--state", "ESTABLISHED,RELATED", "-j", "ACCEPT"],
            ["-A", CHAIN, "-d", "fe80::/10", "-j", "ACCEPT"],
            ["-A", CHAIN, "-d", "2606:4700::/32", "-j", "ACCEPT"],
            ["-A", CHAIN, "-o", iface, "-j", "ACCEPT"],
            ["-A", CHAIN, "-j", "DROP"],
        ]

    def installed(self) -> bool:
        if self.cfg.proxy_mode:
            return False        # there is no guard in proxy mode, and no probe
        ok4, _ = self._ipt(False, "-C", "OUTPUT", "-j", CHAIN)
        ok6, _ = self._ipt(True, "-C", "OUTPUT", "-j", CHAIN)
        return ok4 == 0 and ok6 == 0

    def mode(self) -> str:
        """The guard dialect currently installed, as recorded in state.json."""
        if self.state is None:
            return GUARD_OFF
        try:
            return str(self.state.load().get("guard_mode") or GUARD_OFF)
        except Exception:
            return GUARD_OFF

    def _record_mode(self, mode: str, why: str = "") -> None:
        if self.state is None:
            return
        try:
            self.state.update(guard_mode=mode, guard_reason=why)
        except Exception:
            pass

    def install(self, mode: str = GUARD_TUNNEL) -> bool:
        avail, why = self.available()
        if not avail:
            self.log(f"kill-switch not installed: {why}", "WARN")
            return False
        mode, degraded_why = self.effective_mode(mode)
        if mode == GUARD_OFF:
            self.log(f"kill-switch NOT installed: {degraded_why} — the machine "
                     f"keeps its internet and the real IP may be visible", "SECURITY")
            self.teardown()
            self._record_mode(GUARD_OFF, degraded_why)
            return False
        for v6, rules in ((False, self._rules_v4(mode)),
                          (True, self._rules_v6(mode))):
            self._ipt(v6, "-N", CHAIN)
            self._ipt(v6, "-F", CHAIN)
            for rule in rules:
                self._ipt(v6, *rule)
            rc, out = self._ipt(v6, "-C", "OUTPUT", "-j", CHAIN)
            if rc != 0:
                self._ipt(v6, "-I", "OUTPUT", "-j", CHAIN)
        self._record(True)
        self._record_mode(mode, "proxy-compatible: egress scoped to the account that "
                               "runs opencode" if mode == GUARD_PROXY
                         else ("riseup: egress scoped to the Riseup interface "
                               "and its gateway" if mode == GUARD_RISEUP
                               else "tunnel: egress scoped to the WARP interface"))
        self.log(f"kill-switch installed (v4+v6, {mode} mode)")
        return True

    def lift(self) -> None:
        """Remove the OUTPUT jumps. The (empty-ish) chain is kept."""
        if self.cfg.proxy_mode:
            return
        self._record(False)
        for v6 in (False, True):
            for _ in range(5):  # tolerate duplicates left by older versions
                rc, _ = self._ipt(v6, "-D", "OUTPUT", "-j", CHAIN)
                if rc != 0:
                    break
        self._record_mode(GUARD_OFF, "lifted: nothing is carrying traffic right now")
        self.log("kill-switch lifted (traffic goes out on the real interface)")

    def teardown(self) -> None:
        if self.cfg.proxy_mode:
            return
        for v6 in (False, True):
            for _ in range(5):
                rc, _ = self._ipt(v6, "-D", "OUTPUT", "-j", CHAIN)
                if rc != 0:
                    break
            self._ipt(v6, "-F", CHAIN)
            self._ipt(v6, "-X", CHAIN)
        self._record(False)
        self._record_mode(GUARD_OFF, "removed")
        self.log("kill-switch removed")


# --------------------------------------------------------------------------
# core: rotation
# --------------------------------------------------------------------------

class RotationError(RuntimeError):
    pass


class PsiphonError(RuntimeError):
    pass


def _scrub_proxy_env(env: dict) -> dict:
    """Remove every proxy variable from a child's environment.

    The tunnel core (and OpenVPN) must dial the provider directly. If it
    inherits OUC's own HTTP bridge it recurses: the bridge points at the tunnel
    that is still starting, so the tunnel can never bootstrap. Both cases and
    the ALL_PROXY family are removed; NO_PROXY is kept because it only narrows
    bypasses and is harmless without a proxy.
    """
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy",
                "FTP_PROXY", "ftp_proxy"):
        env.pop(key, None)
    return env


def _route_generation(st: dict) -> int:
    try:
        return int(st.get("route_generation") or 0)
    except (TypeError, ValueError):
        return 0


def _next_route_generation(st: dict) -> int:
    return _route_generation(st) + 1


def _bridge_socks_host_for(cfg: Config, backend: str) -> str:
    """The host the bridge must dial for a given backend."""
    if backend == BACKEND_RISEUP:
        return getattr(cfg, "riseup_socks_host", "") or "127.0.0.1"
    return "127.0.0.1"


class Psiphon:
    """Owns the psiphon-tunnel-core process, exactly one at a time.

    Rotation is *not* a bare restart: the datastore is kept (so the verified
    server list stays cached and a tunnel forms in 8-11 s), `DisableReplay` is
    set every time (a restart that replays cached dial parameters lands on the
    same exit), and the region advances every rotation. SIGUSR2 is deliberately
    never used: in the ConsoleClient it dumps runtime profiles and does not
    move the exit.
    """

    # Two shapes must both count as "a tunnel is up":
    #   default JSON   {"data": {"count": 1}, "noticeType": "Tunnels"}
    #   -formatNotices 2026-11-14T14:35:58.395Z Tunnels {"count":1}
    # We spawn with -formatNotices, so the console shape is the one that
    # actually arrives; matching only the JSON shape made a perfectly healthy
    # tunnel look like "no tunnel within Ns" and blocked every escalation.
    TUNNEL_RE = re.compile(r'(?:"noticeType"\s*:\s*"Tunnels"'
                           r'|(?:^|\s)Tunnels\s*\{)')
    COUNT_RE = re.compile(r'"count"\s*:\s*(\d+)')

    def __init__(self, cfg: Config, log: "Log | None" = None):
        self.cfg = cfg
        self.log = log if log is not None else (lambda *a, **k: None)
        self._lines: list = []
        self._log_fh = None
        self._connected = threading.Event()
        self._proc = None
        self._reader = None

    # -- discovery -------------------------------------------------------
    def available(self) -> tuple:
        path = self.cfg.psiphon_bin or ""
        if not path:
            return False, "psiphon-tunnel-core not found (set OUC_PSIPHON_BIN)"
        if not os.path.isfile(path):
            return False, f"psiphon binary missing: {path}"
        if not os.access(path, os.X_OK):
            return False, f"psiphon binary is not executable: {path}"
        return True, path

    def config_valid(self) -> tuple:
        """Is the on-disk bootstrap config present and well-formed?

        The config is (re)written by write_config() on every start, so a
        missing file is not an error — it is generated on demand. A present
        but unparsable or key-missing file is: the tunnel would fail to start
        with a provider-looking error. doctor reports it so the cause is
        obvious. Returns (ok, detail); ok is True when the config is absent
        (will be generated) or valid.
        """
        path = self.cfg.psiphon_config
        if not os.path.exists(path):
            return True, "not yet generated (written on first start)"
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return False, f"unparsable: {exc}"
        if not isinstance(data, dict):
            return False, "not a JSON object"
        required = ("PropagationChannelId", "SponsorId",
                    "RemoteServerListSignaturePublicKey", "RemoteServerListURLs",
                    "EgressRegion", "DisableReplay", "LocalSocksProxyPort",
                    "DataRootDirectory")
        missing = [k for k in required if k not in data]
        if missing:
            return False, f"missing keys: {', '.join(missing)}"
        return True, f"valid ({path})"

    def pid(self) -> int:
        pid = read_pidfile(self.cfg.psiphon_pid_file)
        if not pid or not pid_alive(pid):
            return 0
        # A recycled PID is not our tunnel. Verify the command line.
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return 0
        # Match the family, not one exact spelling: the shipped binary can be
        # renamed, wrapped, or built per-arch (psiphon-tunnel-core-x86_64).
        # An exact-string test made `pid()` report "dead" for a healthy tunnel,
        # which made the supervisor restart it every tick.
        return pid if "psiphon" in cmd.lower() else 0

    def socks_open(self) -> bool:
        return port_open("127.0.0.1", self.cfg.psiphon_socks_port)

    def socks(self) -> str:
        return f"127.0.0.1:{self.cfg.psiphon_socks_port}"

    # -- configuration ---------------------------------------------------
    def _bootstrap(self) -> dict:
        """The four public bootstrap values, plus the two companion keys."""
        def url_entry(u: str) -> dict:
            return {"URL": base64.b64encode(u.encode()).decode(),
                    "OnlyAfterAttempts": 0, "SkipVerify": False}
        return {
            "PropagationChannelId": PSIPHON_PROPAGATION_CHANNEL_ID,
            "SponsorId": PSIPHON_SPONSOR_ID,
            "RemoteServerListSignaturePublicKey": PSIPHON_SERVER_LIST_SIGNATURE_KEY,
            "RemoteServerListURLs": [url_entry(u) for u in PSIPHON_SERVER_LIST_URLS],
            "ObfuscatedServerListRootURLs": [
                url_entry(u.replace("/server_list_compressed", "/osl"))
                for u in PSIPHON_SERVER_LIST_URLS],
            "ServerEntrySignaturePublicKey": "sHuUVTWaRyh5pZwy4UguSgkwmBe0EHtJJkoF5WrxmvA=",
            "ExchangeObfuscationKey": "DpXzloJk1Hw6aSzmKKky0xcahsEHubch81Mi6K0XMlU=",
        }

    def _seed(self) -> dict:
        """Optional operator seed: a JSON file path or an inline JSON string."""
        raw = (self.cfg.psiphon_config_seed or "").strip()
        if not raw:
            return {}
        try:
            if raw.startswith("{"):
                return json.loads(raw)
            with open(raw) as fh:
                return json.load(fh) or {}
        except Exception as exc:
            self.log(f"psiphon: ignoring unreadable config seed ({exc})", "WARN")
            return {}

    def config_dict(self, region: str, wait: "float | None" = None) -> dict:
        data = self._bootstrap()
        data.update(self._seed())
        # The wait budget is the one the caller actually gave this launch. The
        # controller retries a cold bootstrap with a longer wait; writing the
        # configured default here made the tunnel core give up on its own
        # before the controller's deadline, so the longer retry could never
        # work.
        establish = max(5, int(wait if wait is not None else self.cfg.psiphon_start_wait))
        data.update({
            # rotation mechanics (v2.5.0)
            "EgressRegion": (region or "").upper(),
            "DisableReplay": True,
            "LocalSocksProxyPort": self.cfg.psiphon_socks_port,
            "LocalHttpProxyPort": self.cfg.psiphon_http_port,
            # the datastore is the cache that makes the next tunnel fast
            "DataRootDirectory": self.cfg.psiphon_data,
            "DataStoreDirectory": self.cfg.psiphon_data,
            "RemoteServerListDownloadFilename": "remote_server_list",
            "ClientVersion": "3",
            "ClientPlatform": "Android",
            "TunnelWholeDevice": 1,
            "EmitDiagnosticNotices": True,
            "EstablishTunnelTimeoutSeconds": establish,
            "LogFilename": self.cfg.psiphon_log,
        })
        return data

    def write_config(self, region: str, wait: "float | None" = None) -> dict:
        data = self.config_dict(region, wait=wait)
        _own_path(self.cfg.psiphon_dir, directory=True)
        _own_path(self.cfg.psiphon_data, directory=True)
        atomic_write_json(self.cfg.psiphon_config, data, mode=0o644)
        return data

    # -- lifecycle -------------------------------------------------------
    def _orphan_pids(self) -> list:
        """Tunnels this controller owns, found by config path, not by pidfile.

        The same failure the bridge had (v2.4.2): the pidfile can be missing or
        stale while the process still holds the SOCKS port, and then every new
        tunnel fails to bind for reasons that look like a provider problem.
        Ownership is the evidence: the process must reference *our* config.
        """
        mine = os.path.abspath(self.cfg.psiphon_config)
        found = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return found
        for entry in entries:
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as fh:
                    cmd = fh.read().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            # Ownership is the config path, not the binary's name. A tunnel is
            # ours when it was told to run our config — that is true of the real
            # psiphon-tunnel-core and of any stand-in a test uses, and it stays
            # true if the binary is ever renamed or wrapped.
            if mine in cmd and "-config" in cmd:
                found.append(int(entry))
        return found

    def stop(self, timeout: float = 10.0) -> bool:
        """Stop our tunnel — and keep looking even if the pidfile lies.

        Measured live: a tunnel that had been SIGKILLed earlier left a stale
        pidfile, and `ouc stop` returned here without ever reaching the orphan
        sweep below, so the *next* tunnel (started by a chaos phase, then by
        `ouc hop`) survived the teardown. The audit found one orphan process
        and a listening SOCKS port after a clean stop. A missing pidfile is a
        reason to look harder, never a reason to stop looking.
        """
        pid = self.pid()
        stopped = False
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
                stopped = True
            except OSError:
                stopped = False
        if not stopped and not self._orphan_pids():
            try:
                if os.path.exists(self.cfg.psiphon_pid_file):
                    os.unlink(self.cfg.psiphon_pid_file)
            except OSError:
                pass
            self._close_log()
            return False
        deadline = time.monotonic() + timeout
        while pid and time.monotonic() < deadline:
            if not pid_alive(pid):
                break
            time.sleep(0.2)
        if pid and pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            self.log(f"psiphon: pid {pid} ignored SIGTERM, sent SIGKILL", "WARN")
            time.sleep(0.3)
        # Reap anything else of ours that the pidfile did not know about, and
        # wait for it to actually go. A sweep that fires SIGTERM and returns
        # leaves a process that is still exiting when the caller checks, which
        # is how a stopped tunnel looked like a surviving one to the audit.
        orphans = [p for p in self._orphan_pids() if p != pid]
        for extra in orphans:
            try:
                os.kill(extra, signal.SIGTERM)
                self.log(f"psiphon: reaped orphaned tunnel pid {extra}")
            except OSError:
                pass
        if orphans:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and any(pid_alive(p) for p in orphans):
                time.sleep(0.2)
            for extra in orphans:
                if pid_alive(extra):
                    try:
                        os.kill(extra, signal.SIGKILL)
                    except OSError:
                        pass
            time.sleep(0.2)
        try:
            os.unlink(self.cfg.psiphon_pid_file)
        except OSError:
            pass
        if pid:
            self.log(f"psiphon: stopped pid {pid}")
        self._close_log()
        return True

    def rebootstrap(self, region: str) -> tuple:
        """Try a clean datastore; preserve the old one if bootstrap fails.

        The caller must hold rotation.lock. The backup is a sibling directory
        so it remains on the same filesystem. A prior interrupted transaction
        is restored before another clean bootstrap is attempted.
        """
        data = os.path.abspath(self.cfg.psiphon_data)
        backup = data + ".ouc-cache-backup"
        try:
            self.stop()
            if self._orphan_pids() or self.socks_open():
                return False, "Psiphon did not release its tunnel; cache unchanged"
        except OSError as exc:
            return False, f"could not stop Psiphon; cache unchanged: {exc}"
        try:
            if os.path.lexists(backup):
                if os.path.islink(backup) or not os.path.isdir(backup) or os.path.islink(data):
                    return False, "cannot safely restore Psiphon datastore backup"
                if os.path.exists(data):
                    shutil.rmtree(data)
                os.rename(backup, data)
                self.log("psiphon: restored an interrupted cache backup", "WARN")
            if os.path.islink(data) or not os.path.isdir(data):
                return False, "Psiphon datastore is not a real directory; cache unchanged"
            config = os.path.abspath(self.cfg.psiphon_config)
            relative = os.path.relpath(config, data)
            config_inside = relative != os.pardir and not relative.startswith(os.pardir + os.sep)
            if config_inside and (os.path.islink(config) or not os.path.isfile(config)):
                return False, "cannot safely preserve Psiphon config; cache unchanged"
            os.rename(data, backup)
        except OSError as exc:
            return False, f"could not back up Psiphon datastore: {exc}"
        try:
            os.mkdir(data, os.stat(backup).st_mode & 0o777)
            if config_inside:
                target = os.path.join(data, relative)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(os.path.join(backup, relative), target)
            ok, detail = self.start(region)
            if ok:
                try:
                    shutil.rmtree(backup)
                except OSError as exc:
                    self.log(f"psiphon: clean bootstrap succeeded; backup retained at {backup}: {exc}", "WARN")
                return True, detail
            self.stop()
            if self._orphan_pids() or self.socks_open():
                return False, f"clean bootstrap failed; backup retained at {backup}: {detail}"
            shutil.rmtree(data)
            os.rename(backup, data)
            return False, f"clean bootstrap failed; datastore restored: {detail}"
        except Exception as exc:
            try:
                self.stop()
                if self._orphan_pids() or self.socks_open():
                    raise OSError("tunnel still running")
                if os.path.islink(data):
                    raise OSError("refusing to overwrite a datastore symlink")
                if os.path.isdir(data):
                    shutil.rmtree(data)
                if os.path.lexists(data):
                    raise OSError("refusing to overwrite an unexpected datastore path")
                os.rename(backup, data)
            except OSError as restore_exc:
                return False, f"cache recovery failed; backup retained at {backup}: {restore_exc}"
            return False, f"clean bootstrap failed; datastore restored: {exc}"

    def _close_log(self) -> None:
        fh, self._log_fh = self._log_fh, None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass

    def _note(self, line: str) -> None:
        """Record one notice line and notice when a tunnel comes up."""
        if not line:
            return
        self._lines.append(line)
        del self._lines[:-400]
        if self.TUNNEL_RE.search(line):
            m = self.COUNT_RE.search(line)
            if m and int(m.group(1)) >= 1:
                self._connected.set()

    def _pump(self, proc) -> None:
        """Follow this launch's notices in its log file.

        Not a pipe: the tunnel must outlive the command that started it. If the
        child's stdout is a pipe owned by `ouc hop`, that process exiting
        closes the read end and the tunnel dies of EPIPE moments after the
        rotation reports success — which is exactly what happened on a live
        host (the bridge then answered 502 to every request).
        """
        try:
            # A separate read handle from the offset this launch started at, so
            # nothing written between spawn and open is missed.
            fh = open(self.cfg.psiphon_log, "rb")
            fh.seek(int(getattr(self, "_log_start", 0) or 0))
        except OSError:
            return
        try:
            while True:
                if fh is not None:
                    chunk = fh.read()
                else:
                    break
                if chunk:
                    for raw in chunk.splitlines():
                        self._note(raw.decode(errors="replace").rstrip())
                    continue
                if proc.poll() is not None:
                    # drain whatever is left, then stop
                    rest = fh.read() if fh is not None else b""
                    for raw in (rest or b"").splitlines():
                        self._note(raw.decode(errors="replace").rstrip())
                    return
                time.sleep(0.2)
        except Exception:
            return

    def start(self, region: str, wait: float | None = None) -> tuple:
        """Stop any owned tunnel, write the config, spawn, wait for Tunnels."""
        ok, detail = self.available()
        if not ok:
            return False, detail
        self.stop()
        self._close_log()
        # A listener we do not own is not our tunnel. Refuse instead of
        # reporting success and routing every request into it.
        if self.socks_open():
            owner, cmd = port_owner(self.cfg.psiphon_socks_port)
            self.log(f"psiphon: port {self.cfg.psiphon_socks_port} is already held "
                     f"by pid {owner or '?'} ({cmd[:80]!r}) — refusing to start "
                     f"over an unowned listener", "SECURITY")
            return False, (f"port {self.cfg.psiphon_socks_port} is held by "
                           f"pid {owner or '?'} ({cmd[:60] or 'unknown'}); refusing "
                           f"to trust it")
        cfg_data = self.write_config(region, wait=wait)
        argv = [self.cfg.psiphon_bin, "-config", self.cfg.psiphon_config,
                "-formatNotices"]
        self._connected.clear()
        self._lines = []
        env = _scrub_proxy_env(dict(os.environ))
        try:
            mkdirp(os.path.dirname(self.cfg.psiphon_log), 0o755)
            try:
                self._log_start = os.path.getsize(self.cfg.psiphon_log)
            except OSError:
                self._log_start = 0
            self._log_fh = open(self.cfg.psiphon_log, "ab", buffering=0)
        except OSError as exc:
            return False, f"cannot open psiphon log: {exc}"
        try:
            proc = subprocess.Popen(argv, stdout=self._log_fh,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=True, bufsize=0)
        except OSError as exc:
            return False, f"cannot start psiphon: {exc}"
        self._proc = proc
        with open(self.cfg.psiphon_pid_file, "w") as fh:
            fh.write(str(proc.pid))
        try:
            os.chmod(self.cfg.psiphon_pid_file, 0o644)
        except OSError:
            pass
        self._reader = threading.Thread(target=self._pump, args=(proc,), daemon=True)
        self._reader.start()
        self.log(f"psiphon: started pid {proc.pid} region={cfg_data.get('EgressRegion') or 'auto'} "
                 f"(DisableReplay=true, socks {self.cfg.psiphon_socks_port})")
        def failed(detail: str) -> tuple:
            """A launch that did not become a usable tunnel owns nothing.

            Measured on a disposable host: when every region was walled, each
            failed attempt left its child running, so `ouc hop` returned a
            failure while two walled tunnels were still holding memory and
            fighting over the SOCKS port. The next attempt would SIGTERM the
            pidfile's pid and leave the other one behind — an orphan per
            failed region, which is exactly what the "zero orphans" promise
            forbids. If we did not get a tunnel, we do not keep the process.
            """
            try:
                if proc.poll() is None:
                    proc.terminate()
                    for _ in range(25):
                        if proc.poll() is not None:
                            break
                        time.sleep(0.2)
                    if proc.poll() is None:
                        proc.kill()
                        time.sleep(0.2)
            except OSError:
                pass
            self._close_log()
            try:
                os.unlink(self.cfg.psiphon_pid_file)
            except OSError:
                pass
            self.log(f"psiphon: launch did not produce a tunnel — pid {proc.pid} "
                     f"stopped ({detail[:120]})", "WARN")
            return False, detail

        budget = float(self.cfg.psiphon_start_wait if wait is None else wait)
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = " | ".join(self._lines[-3:])
                return failed(f"psiphon exited rc={proc.returncode} {tail}"[:300])
            if self._connected.wait(0.5):
                break
        if not self._connected.is_set():
            # No Tunnels notice: say what actually happened, do not guess.
            tail = next((l for l in reversed(self._lines)
                         if '"error"' in l or "Error" in l), "")
            return failed(f"no tunnel within {budget:.0f}s"
                          + (f": {tail[:200]}" if tail else ""))
        # The notice means the tunnel is up; the SOCKS port follows immediately.
        # Someone else may bind it in that window, so check the owner, not just
        # the fact that something is listening.
        for _ in range(40):
            if self.socks_open():
                owner, cmd = port_owner(self.cfg.psiphon_socks_port)
                if owner and owner != proc.pid:
                    self.log(f"psiphon: SOCKS port {self.cfg.psiphon_socks_port} was "
                             f"taken by pid {owner} ({cmd[:60]!r}) during startup",
                             "SECURITY")
                    return failed(f"the SOCKS port was taken by pid {owner} "
                                  f"({cmd[:60] or 'unknown'}) during startup")
                return True, "tunnel up"
            time.sleep(0.25)
        return failed("tunnel reported up but the SOCKS port never opened")

    def status(self) -> dict:
        ok, detail = self.available()
        pid = self.pid()
        return {"available": ok, "binary": detail if ok else "",
                "missing": "" if ok else detail, "running": bool(pid),
                "pid": pid, "socks": self.socks(),
                "socks_open": self.socks_open(),
                "config": self.cfg.psiphon_config,
                "data_dir": self.cfg.psiphon_data,
                "regions": self.cfg.psiphon_regions,
                "last_lines": self._lines[-5:]}


class RiseupError(RuntimeError):
    pass


# Keep the Popen objects for Riseup engines alive. `subprocess` warns (and can
# leave a zombie) when a still-running Popen is garbage-collected; the
# supervisor starts a new engine per rotation and does not keep the local
# variable that created it. Pruned on every new start.
_ENGINE_PROCS: list = []


def _http_fetch(url: str, *, method: str = "POST", timeout: int = 25) -> bytes:
    """Fetch a provider document with the stdlib only (no proxy recursion).

    An explicit empty ProxyHandler is load-bearing: urllib otherwise honours
    HTTP(S)_PROXY from the environment, which during a fallback points at OUC's
    own bridge. The certificate request would then be tunnelled through the
    backend that is still starting, and bootstrap could never finish.
    """
    data = b"" if method == "POST" else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"User-Agent": f"{BRAND}/{VERSION}",
                 "Accept": "*/*"})
    if method == "POST":
        req.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _riseup_ip_from_iface(iface: str) -> str:
    """The IPv4 address OpenVPN assigned to the tun device, if any."""
    try:
        p = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", iface],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if p.returncode != 0:
        return ""
    for line in (p.stdout or "").splitlines():
        parts = line.split()
        for i, part in enumerate(parts):
            if part == "inet" and i + 1 < len(parts):
                return parts[i + 1].split("/", 1)[0]
    return ""


def _riseup_bind(sock, iface: str, tun_ip: str, family: int,
                 allow_unbound: bool = False) -> None:
    """Pin a socket to the Riseup device (and its IPv4 source when possible)."""
    if not allow_unbound:
        try:
            sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_BINDTODEVICE", 25),
                            iface.encode() + b"\0")
        except OSError as exc:
            raise OSError(f"cannot bind to {iface}: {exc}") from exc
    if family == socket.AF_INET and tun_ip:
        sock.bind((tun_ip, 0))


def _riseup_dns_a(name: str, iface: str, tun_ip: str, server: str,
                  timeout: float = 4.0, allow_unbound: bool = False) -> list[str]:
    """Resolve an A record through the tunnel's own resolver.

    This is deliberately not `getaddrinfo`: the host resolver would send the
    query out of the physical interface, which is a DNS leak even when the TCP
    payload is tunnelled. The Riseup resolver lives inside the tun's connected
    route, so a device-bound UDP socket reaches it through the VPN.
    """
    qid = random.randint(0, 0xFFFF)
    q = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for part in name.rstrip(".").split("."):
        raw = part.encode("idna")[:63]
        q += bytes([len(raw)]) + raw
    q += b"\0" + struct.pack("!HH", 1, 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        _riseup_bind(sock, iface, tun_ip, socket.AF_INET, allow_unbound)
        sock.settimeout(timeout)
        sock.sendto(q, (server, 53))
        data, _ = sock.recvfrom(4096)
    finally:
        sock.close()
    if len(data) < 12 or struct.unpack("!H", data[:2])[0] != qid:
        return []
    ancount = struct.unpack("!H", data[6:8])[0]
    off = 12
    while off < len(data) and data[off]:
        off += data[off] + 1
    off += 5
    out = []
    for _ in range(ancount):
        if off >= len(data):
            break
        while off < len(data) and (data[off] & 0xC0) != 0xC0 and data[off]:
            off += data[off] + 1
        off += 2 if off < len(data) and (data[off] & 0xC0) == 0xC0 else 1
        if off + 10 > len(data):
            break
        typ, _cls, _ttl, rdlen = struct.unpack("!HHIH", data[off:off + 10])
        off += 10
        if typ == 1 and rdlen == 4 and off + 4 <= len(data):
            out.append(socket.inet_ntoa(data[off:off + 4]))
        off += rdlen
    return out


def _riseup_connect(host: str, port: int, iface: str, tun_ip: str,
                    dns_server: str, log=None,
                    allow_unbound: bool = False):
    """Connect to a target from inside the Riseup tunnel."""
    addresses: list[tuple] = []
    try:
        socket.inet_pton(socket.AF_INET, host)
        addresses = [(socket.AF_INET, host)]
    except OSError:
        try:
            socket.inet_pton(socket.AF_INET6, host)
            addresses = [(socket.AF_INET6, host)]
        except OSError:
            for ip in _riseup_dns_a(host, iface, tun_ip, dns_server,
                                    allow_unbound=allow_unbound):
                addresses.append((socket.AF_INET, ip))
            if not addresses:
                # A DNS fallback is a leak, but refusing every name would make
                # the backend unusable on networks that block the tunnel's
                # resolver. Say so loudly; the TCP path still uses the tun.
                if log:
                    log("riseup: DNS through the tunnel failed for "
                        f"{host!r}; falling back to the host resolver (DNS leak)",
                        "WARN")
                try:
                    info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                except OSError as exc:
                    raise OSError(f"cannot resolve {host}: {exc}") from exc
                addresses = [(i[0], i[4][0]) for i in info]
    last = None
    for family, ip in addresses:
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            _riseup_bind(sock, iface, tun_ip, family, allow_unbound)
            sock.settimeout(20)
            sock.connect((ip, port))
            return sock
        except OSError as exc:
            last = exc
            sock.close()
    raise OSError(f"cannot connect to {host}:{port} through {iface}: {last}")


def run_riseup_socks(listen_host: str, listen_port: int, iface: str,
                     tun_ip: str, dns_server: str = "10.41.0.1",
                     log=None, allow_unbound: bool = False) -> int:
    """SOCKS5 relay whose outbound sockets are bound to the Riseup tunnel.

    The bridge (and therefore opencode) only understands an HTTP proxy; the
    Riseup tunnel is a kernel device, not a SOCKS server. This process is the
    missing adapter. It is intentionally root-owned and detached: binding a
    socket to a tun device needs CAP_NET_RAW, while the bridge and opencode stay
    unprivileged.
    """
    if not allow_unbound and os.geteuid() != 0:
        msg = ("riseup-socks needs root: binding outbound sockets to "
               f"{iface} requires CAP_NET_RAW")
        if log:
            log(msg, "ERROR")
        print(msg, file=sys.stderr)
        return 1

    def handle(conn):
        upstream = None
        try:
            head = conn.recv(2)
            if len(head) != 2 or head[0] != 5:
                return
            methods = conn.recv(head[1])
            if b"\x00" not in methods:
                conn.sendall(b"\x05\xff")
                return
            conn.sendall(b"\x05\x00")
            req = b""
            while len(req) < 4:
                chunk = conn.recv(4 - len(req))
                if not chunk:
                    return
                req += chunk
            if req[0] != 5 or req[1] != 1:
                conn.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            atyp = req[3]
            if atyp == 1:
                host = socket.inet_ntoa(_recv_exact(conn, 4))
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact(conn, 16))
            elif atyp == 3:
                n = _recv_exact(conn, 1)[0]
                # SOCKS5 carries an ASCII/IDNA name. Python's idna codec does
                # not accept an error handler ("Unsupported error handling:
                # replace"), and that exception turned every hostname request
                # into a SOCKS failure even though numeric targets worked.
                host = _recv_exact(conn, n).decode("utf-8", "replace")
            else:
                conn.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            port = struct.unpack("!H", _recv_exact(conn, 2))[0]
            upstream = _riseup_connect(host, port, iface, tun_ip, dns_server,
                                       log=log, allow_unbound=allow_unbound)
            conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0")
                         + b"\x00\x00")
            down = threading.Thread(target=_pump, args=(upstream, conn),
                                    daemon=True)
            down.start()
            _pump(conn, upstream)
            down.join()
        except Exception as exc:
            try:
                conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
            except OSError:
                pass
            if log:
                log(f"riseup-socks: {exc}", "WARN")
        finally:
            for sock in (conn, upstream):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((listen_host, int(listen_port)))
    except OSError as exc:
        if log:
            log(f"riseup-socks: cannot bind {listen_host}:{listen_port}: {exc}",
                "ERROR")
        return 1
    srv.listen(64)
    if log:
        log(f"riseup-socks listening on socks5://{listen_host}:{listen_port} "
            f"-> {iface} ({tun_ip or 'no ip'})")
    while True:
        try:
            conn, _ = srv.accept()
        except OSError:
            continue
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


def _recv_exact(sock, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("short read")
        buf += chunk
    return buf


class Riseup:
    """Owns the host-mode OpenVPN tunnel and its userspace SOCKS5 relay.

    Riseup is the third rung: it is a real VPN provider with an anonymous
    certificate API, so it needs no account and no provider SDK. The tunnel is
    deliberately `--route-nopull` and host-mode; the relay binds every outbound
    socket to the tun device. That keeps WARP's routing untouched and avoids a
    network namespace or policy-routing rules.
    """

    def __init__(self, cfg: Config, log: "Log | None" = None):
        self.cfg = cfg
        self.log = log if log is not None else (lambda *a, **k: None)
        self._eip: dict | None = None
        self._riseup_proxy_check: tuple | None = None

    def engine_bin(self) -> str:
        """The process that owns the tunnel: openvpn or the userspace helper."""
        if self.cfg.riseup_mode == "proxy":
            return self.cfg.riseup_proxy_bin or ""
        return self.cfg.riseup_bin or ""

    def tls_name(self, gateway: str = "") -> str:
        """The effective certificate name written into the profile.

        Riseup's gateway certificate is issued for the short node name
        (`vpn02-par`), not the public DNS name. An explicit override wins; the
        fallback matches `config_text`, so status and the generated profile
        cannot disagree.
        """
        return (self.cfg.riseup_tls_server_name
                or (gateway or self.cfg.riseup_gateway or "").split(".")[0])

    def proxy_ready_file(self) -> str:
        """Marker the bundled helper writes only after a real tunnel probe."""
        return self.cfg.riseup_config + ".singbox.json.ready"

    def proxy_failure_file(self) -> str:
        """Marker the bundled helper writes when its health gate gives up."""
        return self.cfg.riseup_config + ".singbox.json.failed"

    def consume_failure(self, max_age: float = 300.0) -> str:
        """Read and delete the helper's hard-failure marker.

        The helper runs detached, so its non-zero exit is otherwise invisible
        to the supervisor. A fresh marker means the health gate killed sing-box
        on purpose: restarting that gateway would just repeat the failure, so
        the caller escalates to the next backend. Stale markers are ignored.
        """
        path = self.proxy_failure_file()
        try:
            info = os.stat(path)
            with open(path, "r", errors="replace") as fh:
                detail = fh.read().strip()
            os.unlink(path)
        except OSError:
            return ""
        if time.time() - info.st_mtime > max_age:
            return ""
        return detail[:300] or "helper exited non-zero"

    def _port_owner_ok(self, pid: int, host: str, port: int) -> tuple:
        """Accept the helper itself or the sing-box child it supervises."""
        owner, cmd = (port_owner(port)
                      if host in ("127.0.0.1", "localhost") else (0, ""))
        if not owner or owner == pid or pid_ppid(owner) == pid:
            return True, ""
        return False, (f"{host}:{port} is held by pid {owner} "
                       f"({cmd[:60] or 'unknown'}); refusing to trust it")

    def engine_name(self) -> str:
        if self.cfg.riseup_mode == "proxy":
            return (os.path.basename(self.cfg.riseup_proxy_bin or "")
                    or "riseup-proxy")
        return "openvpn"

    # -- discovery -------------------------------------------------------
    def available(self) -> tuple:
        if self.cfg.riseup_mode_error:
            return False, self.cfg.riseup_mode_error
        if self.cfg.riseup_mode == "proxy":
            path = self.engine_bin()
            if not path:
                return False, ("Riseup proxy mode needs the built-in userspace "
                               "helper; build it with "
                               "helpers/riseup-proxy/build.sh or set "
                               "OUC_RISEUP_PROXY_BIN")
            if not os.path.isfile(path):
                return False, f"userspace Riseup proxy missing: {path}"
            if not os.access(path, os.X_OK):
                return False, f"userspace Riseup proxy is not executable: {path}"
            # The bundled helper is a thin launcher for the pinned sing-box
            # binary. Ask it to validate that binary once per mtime so a
            # half-finished build is reported by status/doctor instead of
            # failing only after a hop.
            if os.path.basename(path) == "ouc-riseup-proxy":
                try:
                    key = (path, os.path.getmtime(path))
                except OSError:
                    key = (path, 0)
                if self._riseup_proxy_check and self._riseup_proxy_check[0] == key:
                    return self._riseup_proxy_check[1]
                try:
                    proc = subprocess.run(
                        [path, "--check"], stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, text=True, timeout=15)
                    if proc.returncode == 0:
                        result = (True, path)
                    else:
                        detail = (proc.stderr or proc.stdout).strip().splitlines()
                        result = (False, detail[-1] if detail else
                                  f"userspace Riseup proxy check failed "
                                  f"rc={proc.returncode}")
                except (OSError, subprocess.SubprocessError) as exc:
                    result = (False, f"userspace Riseup proxy check failed: {exc}")
                self._riseup_proxy_check = (key, result)
                return result
            return True, path
        path = self.engine_bin()
        if not path:
            return False, "openvpn not found (set OUC_RISEUP_BIN)"
        if not os.path.isfile(path):
            return False, f"openvpn binary missing: {path}"
        if not os.access(path, os.X_OK):
            return False, f"openvpn is not executable: {path}"
        return True, path

    def pid(self) -> int:
        pid = read_pidfile(self.cfg.riseup_pid_file)
        if not pid or not pid_alive(pid):
            return 0
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return 0
        if self.cfg.riseup_mode == "proxy":
            # The bundled helper supervises sing-box instead of exec'ing it, so
            # the pidfile names the helper while the generated config path
            # appears in the sing-box child's command line. Accept either form,
            # and require the private generated path so a stray `sing-box`
            # cannot inherit the pidfile.
            generated = self.cfg.riseup_config + ".singbox.json"
            helper = os.path.basename(self.cfg.riseup_proxy_bin or "")
            if generated in cmd:
                return pid
            if helper and helper in cmd and self.cfg.riseup_config in cmd:
                return pid
            return 0
        needle = self.engine_name().lower()
        return pid if needle and needle in cmd.lower() else 0

    def relay_pid(self) -> int:
        pid = read_pidfile(self.cfg.riseup_relay_pid_file)
        if not pid or not pid_alive(pid):
            return 0
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return 0
        return pid if ("riseup-socks" in cmd or "riseup_socks" in cmd
                       or "riseup_relay" in cmd) else 0

    def _orphan_pids(self) -> list:
        mine = os.path.abspath(self.cfg.riseup_config)
        found = []
        proxy = self.cfg.riseup_mode == "proxy"
        generated = mine + ".singbox.json"
        helper = os.path.basename(self.cfg.riseup_proxy_bin or "")
        needle = self.engine_name().lower()
        try:
            entries = os.listdir("/proc")
        except OSError:
            return found
        for entry in entries:
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as fh:
                    cmd = fh.read().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if proxy:
                if generated in cmd or (helper and helper in cmd
                                        and mine in cmd):
                    found.append(int(entry))
                continue
            if needle and needle in cmd.lower() and mine in cmd:
                found.append(int(entry))
        return found

    def _relay_pids(self) -> list:
        needle = f"{self.cfg.riseup_socks_host}:{self.cfg.riseup_socks_port}"
        found = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return found
        for entry in entries:
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as fh:
                    cmd = fh.read().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if ("riseup-socks" in cmd or "riseup_socks" in cmd
                    or "riseup_relay" in cmd) and needle in cmd:
                found.append(int(entry))
        return found

    def tun_ip(self) -> str:
        if self.cfg.riseup_tun_ip:
            return self.cfg.riseup_tun_ip
        return _riseup_ip_from_iface(self.cfg.riseup_iface)

    def tun_ready(self) -> bool:
        if self.cfg.riseup_skip_tun_check:
            return bool(self.cfg.riseup_tun_ip) or tun_exists(self.cfg.riseup_iface)
        return tun_exists(self.cfg.riseup_iface) and bool(self.tun_ip())

    def connected(self) -> bool:
        if self.cfg.riseup_mode == "proxy":
            if not self.pid():
                return False
            # The bundled helper writes this marker only after a SOCKS5 CONNECT
            # has actually crossed the OpenVPN tunnel. Without it, a listening
            # port is just sing-box waiting to retry an unreachable gateway.
            if (os.path.basename(self.engine_bin()) == "ouc-riseup-proxy"
                    and not os.path.exists(self.proxy_ready_file())):
                return False
            return port_open(self.cfg.riseup_socks_host,
                             self.cfg.riseup_socks_port)
        return (bool(self.pid()) and self.tun_ready()
                and port_open(self.cfg.riseup_socks_host,
                              self.cfg.riseup_socks_port))

    # -- provider documents ---------------------------------------------
    def _read_or_fetch(self, supplied: str, dest: str, url: str,
                       allow_fetch: bool, private: bool = False) -> bytes:
        if supplied:
            with open(supplied, "rb") as fh:
                data = fh.read()
        elif os.path.exists(dest) and not allow_fetch:
            with open(dest, "rb") as fh:
                data = fh.read()
        else:
            data = _http_fetch(url)
        mkdirp(os.path.dirname(dest), 0o700)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                     0o600 if private else 0o644)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        return data

    def prepare(self, allow_fetch: bool = True) -> tuple:
        """Make the CA, client cert/key and gateway list available."""
        try:
            ca = self._read_or_fetch(self.cfg.riseup_ca_file, self.cfg.riseup_ca,
                                     self.cfg.riseup_ca_url, allow_fetch)
            cert = self._read_or_fetch(self.cfg.riseup_cert_file,
                                       self.cfg.riseup_cert, self.cfg.riseup_cert_url,
                                       allow_fetch, private=True)
            eip_path = self.cfg.riseup_eip_file
            if eip_path:
                with open(eip_path, "rb") as fh:
                    eip_raw = fh.read()
            elif (os.path.exists(self.cfg.riseup_eip_cache)
                  and (not allow_fetch
                       or time.time() - os.path.getmtime(self.cfg.riseup_eip_cache)
                       < self.cfg.riseup_refresh)):
                with open(self.cfg.riseup_eip_cache, "rb") as fh:
                    eip_raw = fh.read()
            else:
                eip_raw = _http_fetch(self.cfg.riseup_eip_url)
            mkdirp(self.cfg.riseup_dir, 0o700)
            with open(self.cfg.riseup_eip_cache, "wb") as fh:
                fh.write(eip_raw)
        except Exception as exc:
            return False, f"Riseup configuration unavailable: {exc}"
        if b"BEGIN CERTIFICATE" not in ca:
            return False, "Riseup CA is not a PEM certificate"
        if (b"PRIVATE KEY" not in cert or b"BEGIN CERTIFICATE" not in cert):
            return False, ("Riseup client bundle must contain both a private key "
                           "and a certificate")
        try:
            self._eip = json.loads(eip_raw.decode())
        except Exception as exc:
            return False, f"Riseup gateway list is not JSON: {exc}"
        return True, "ready"

    def gateways(self, refresh: bool = False) -> list[dict]:
        if self._eip is None or refresh:
            ok, _detail = self.prepare(allow_fetch=refresh)
            if not ok:
                return []
        data = self._eip or {}
        out = []
        want = (self.cfg.riseup_gateway or "").strip().lower()
        region = (self.cfg.riseup_region or "").strip().lower()
        for gw in data.get("gateways") or []:
            host = str(gw.get("host") or "")
            ip = str(gw.get("ip_address") or "")
            location = str(gw.get("location") or "")
            if want and want not in (host.lower(), ip.lower(), location.lower()):
                if not (host.lower().startswith(want) or want in host.lower()):
                    continue
            if region and (region not in location.lower()
                           and region not in host.lower()):
                continue
            transport = None
            for t in (gw.get("capabilities") or {}).get("transport") or []:
                if t.get("type") == "openvpn" and "tcp" in (t.get("protocols") or []):
                    transport = t
                    break
            if transport is None:
                for t in (gw.get("capabilities") or {}).get("transport") or []:
                    if t.get("type") == "openvpn":
                        transport = t
                        break
            if transport is None:
                continue
            ports = [str(p) for p in (transport.get("ports") or [])]
            if not ports:
                continue
            preferred = next((p for p in ("443", "80", "1194", "53") if p in ports),
                             ports[0])
            proto = "tcp4" if "tcp" in (transport.get("protocols") or []) else "udp4"
            out.append({"host": host, "ip": ip or host, "port": preferred,
                        "proto": proto, "location": location})
        return out

    def config_text(self, gw: dict, userspace: bool = False) -> str:
        remote = gw.get("ip") or gw.get("host")
        lines = [
            "client",
            f"dev {'tun' if userspace else self.cfg.riseup_iface}",
            "dev-type tun",
            f"proto {gw.get('proto') or 'tcp4'}",
            f"remote {remote} {gw.get('port')}",
            "nobind",
        ]
        if not userspace:
            lines += ["persist-key", "persist-tun"]
        lines += [
            "remote-cert-tls server",
            "auth SHA512",
            "cipher AES-256-GCM",
            "data-ciphers AES-256-GCM",
            "tls-cipher TLS-ECDHE-ECDSA-WITH-AES-256-GCM-SHA384",
            "tls-version-min 1.2",
            "auth-nocache",
            "verb 3",
            f"ca {os.path.abspath(self.cfg.riseup_ca)}",
            f"cert {os.path.abspath(self.cfg.riseup_cert)}",
            f"key {os.path.abspath(self.cfg.riseup_cert)}",
        ]
        if not userspace:
            lines.append("route-nopull")
        else:
            # Riseup's gateway certificate is issued for the short node name
            # (`vpn02-par`), not the public DNS name (`vpn02-par.riseup.net`).
            # The helper uses this as tls.server_name, so Go verifies the chain
            # and the certificate name instead of falling back to unverified
            # TLS. OUC_RISEUP_TLS_SERVER_NAME overrides the derived name.
            tls_name = self.tls_name(gw.get("host") or "")
            if tls_name:
                lines.append(f"# ouc-tls-server-name {tls_name}")
        lines += ["ping 10", "ping-restart 60"]
        return "\n".join(lines) + "\n"

    # -- lifecycle -------------------------------------------------------
    def _write_config(self, gw: dict) -> None:
        mkdirp(self.cfg.riseup_dir, 0o700)
        path = self.cfg.riseup_config
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            fh.write(self.config_text(
                gw, userspace=self.cfg.riseup_mode == "proxy"))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def stop_tunnel(self, timeout: float = 10.0) -> bool:
        pid = self.pid()
        pids = [pid] if pid else []
        for extra in self._orphan_pids():
            if extra not in pids:
                pids.append(extra)
        for p in pids:
            try:
                os.kill(p, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while pids and time.monotonic() < deadline:
            for p in pids:
                _reap_child(p)
            if not any(pid_alive(p) for p in pids):
                break
            time.sleep(0.2)
        for p in pids:
            if pid_alive(p):
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass
            _reap_child(p)
        try:
            os.unlink(self.cfg.riseup_pid_file)
        except OSError:
            pass
        for marker in (self.proxy_ready_file(), self.proxy_failure_file()):
            try:
                os.unlink(marker)
            except OSError:
                pass
        if pids:
            self.log(f"riseup: stopped {self.engine_name()} pid(s) {pids}")
        return bool(pids)

    def stop_relay(self, timeout: float = 5.0) -> bool:
        pids = []
        pid = self.relay_pid()
        if pid:
            pids.append(pid)
        for extra in self._relay_pids():
            if extra not in pids:
                pids.append(extra)
        for p in pids:
            try:
                os.kill(p, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while pids and time.monotonic() < deadline:
            for p in pids:
                _reap_child(p)
            if not any(pid_alive(p) for p in pids):
                break
            time.sleep(0.2)
        for p in pids:
            if pid_alive(p):
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass
            _reap_child(p)
        try:
            os.unlink(self.cfg.riseup_relay_pid_file)
        except OSError:
            pass
        return bool(pids)

    def stop(self) -> bool:
        relay = self.stop_relay()
        tunnel = self.stop_tunnel()
        return relay or tunnel

    def _start_proxy(self, gw: dict, wait: "float | None" = None) -> tuple:
        """Start the userspace OpenVPN-to-SOCKS5 engine.

        The bundled helper is a small Go supervisor for sing-box. It parses the
        profile written by ouc, generates a narrow sing-box configuration, runs
        the pinned binary, and proves the tunnel with a SOCKS5 health probe
        before declaring it ready. It needs no root, no TUN device and no policy
        routing. OUC_RISEUP_PROXY_BIN can replace it with an operator-supplied
        helper that implements the same foreground contract.
        """
        self.stop()
        ready_path = self.proxy_ready_file()
        try:
            os.unlink(ready_path)
        except OSError:
            pass
        try:
            self._write_config(gw)
        except OSError as exc:
            return False, f"cannot write Riseup config: {exc}"
        mkdirp(os.path.dirname(self.cfg.riseup_log), 0o755)
        try:
            log_fh = open(self.cfg.riseup_log, "ab", buffering=0)
        except OSError as exc:
            return False, f"cannot open Riseup log: {exc}"
        host = self.cfg.riseup_socks_host
        port = self.cfg.riseup_socks_port
        bundled = os.path.basename(self.engine_bin()) == "ouc-riseup-proxy"
        argv = [self.engine_bin(),
                "--config", self.cfg.riseup_config,
                "--listen", f"{host}:{port}",
                "--dns", self.cfg.riseup_dns]
        env = _scrub_proxy_env(dict(os.environ))
        try:
            proc = subprocess.Popen(argv, stdout=log_fh, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=True, bufsize=0)
        except OSError as exc:
            log_fh.close()
            return False, f"cannot start the userspace Riseup proxy: {exc}"
        _ENGINE_PROCS.append(proc)
        _ENGINE_PROCS[:] = [p for p in _ENGINE_PROCS if p.poll() is None]
        try:
            with open(self.cfg.riseup_pid_file, "w") as fh:
                fh.write(str(proc.pid))
            os.chmod(self.cfg.riseup_pid_file, 0o644)
        except OSError:
            pass
        budget = float(self.cfg.riseup_start_wait if wait is None else wait)
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log_fh.close()
                tail = self._log_tail()
                return False, (f"userspace Riseup proxy exited "
                               f"rc={proc.returncode} {tail}"[:300])
            # The bundled helper writes this marker only after a SOCKS5 CONNECT
            # crossed the tunnel. Do not call a listening port "up" before then.
            if bundled and not os.path.exists(ready_path):
                time.sleep(0.5)
                continue
            if port_open(host, port):
                ok, detail = self._port_owner_ok(proc.pid, host, port)
                if not ok:
                    log_fh.close()
                    self.stop_tunnel()
                    return False, detail
                log_fh.close()
                self.log(f"riseup: userspace proxy up on {gw.get('host')} "
                         f"({gw.get('ip')}:{gw.get('port')}) socks="
                         f"{host}:{port}")
                return True, "userspace proxy up"
            time.sleep(0.5)
        log_fh.close()
        tail = self._log_tail()
        self.stop_tunnel()
        return False, (f"no healthy userspace Riseup proxy within {budget:.0f}s"
                       + (f": {tail[:200]}" if tail else ""))

    def start(self, gw: dict, wait: "float | None" = None) -> tuple:
        ok, detail = self.available()
        if not ok:
            return False, detail
        if self.cfg.riseup_mode == "proxy":
            return self._start_proxy(gw, wait)
        if os.geteuid() != 0:
            return False, "Riseup TUN mode needs root to create a TUN device"
        self.stop()
        try:
            self._write_config(gw)
        except OSError as exc:
            return False, f"cannot write Riseup config: {exc}"
        mkdirp(os.path.dirname(self.cfg.riseup_log), 0o755)
        try:
            log_fh = open(self.cfg.riseup_log, "ab", buffering=0)
        except OSError as exc:
            return False, f"cannot open Riseup log: {exc}"
        argv = [self.cfg.riseup_bin, "--config", self.cfg.riseup_config,
                "--writepid", self.cfg.riseup_pid_file]
        env = _scrub_proxy_env(dict(os.environ))
        try:
            proc = subprocess.Popen(argv, stdout=log_fh, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=True, bufsize=0)
        except OSError as exc:
            log_fh.close()
            return False, f"cannot start openvpn: {exc}"
        _ENGINE_PROCS.append(proc)
        _ENGINE_PROCS[:] = [p for p in _ENGINE_PROCS if p.poll() is None]
        try:
            with open(self.cfg.riseup_pid_file, "w") as fh:
                fh.write(str(proc.pid))
            os.chmod(self.cfg.riseup_pid_file, 0o644)
        except OSError:
            pass
        budget = float(self.cfg.riseup_start_wait if wait is None else wait)
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log_fh.close()
                tail = self._log_tail()
                return False, f"openvpn exited rc={proc.returncode} {tail}"[:300]
            if self.tun_ready():
                log_fh.close()
                self.log(f"riseup: tunnel up on {gw.get('host')} "
                         f"({gw.get('ip')}:{gw.get('port')}) iface="
                         f"{self.cfg.riseup_iface} ip={self.tun_ip() or '?'}")
                return True, "tunnel up"
            time.sleep(0.5)
        log_fh.close()
        tail = self._log_tail()
        self.stop_tunnel()
        return False, f"no Riseup tunnel within {budget:.0f}s" + (
            f": {tail[:200]}" if tail else "")

    def _log_tail(self, n: int = 3) -> str:
        try:
            with open(self.cfg.riseup_log, "rb") as fh:
                lines = fh.read().decode(errors="replace").splitlines()[-n:]
            return " | ".join(lines)
        except OSError:
            return ""

    def ensure_relay(self) -> tuple:
        host = self.cfg.riseup_socks_host
        port = self.cfg.riseup_socks_port
        if self.cfg.riseup_mode == "proxy":
            # The userspace engine is the SOCKS5 listener; there is no separate
            # relay. Trust the port only when the pidfile names the process
            # that owns it, so a squatter cannot inherit the route.
            if not port_open(host, port):
                return False, "userspace Riseup proxy is not listening"
            pid = self.pid()
            if not pid:
                return False, (f"{host}:{port} is open but the Riseup proxy "
                               "process is not ours")
            if (os.path.basename(self.engine_bin()) == "ouc-riseup-proxy"
                    and not os.path.exists(self.proxy_ready_file())):
                return False, "userspace Riseup proxy has not passed its tunnel probe"
            ok, detail = self._port_owner_ok(pid, host, port)
            if not ok:
                return False, detail
            return True, "userspace proxy up"
        if port_open(host, port):
            pid = self.relay_pid()
            owner, cmd = port_owner(port) if host in ("127.0.0.1", "localhost") else (0, "")
            if pid or ("riseup" in cmd and "socks" in cmd):
                return True, "relay up"
            return False, (f"{host}:{port} is held by pid {owner or '?'} "
                           f"({cmd[:60] or 'unknown'}); refusing to trust it")
        if os.geteuid() != 0:
            return False, "riseup-socks needs root (CAP_NET_RAW)"
        tun_ip = self.tun_ip()
        if not tun_ip and not self.cfg.riseup_skip_tun_check:
            return False, "Riseup tun has no IPv4 address yet"
        mkdirp(self.cfg.riseup_dir, 0o700)
        argv = ([self.cfg.riseup_socks_bin] if self.cfg.riseup_socks_bin
                else [sys.executable, os.path.abspath(__file__), "riseup-socks"])
        argv += ["--listen", f"{host}:{port}",
                 "--iface", self.cfg.riseup_iface,
                 "--tun-ip", tun_ip or "0.0.0.0",
                 "--dns", self.cfg.riseup_dns]
        env = _scrub_proxy_env(dict(os.environ))
        try:
            with open(self.cfg.riseup_relay_log, "ab", buffering=0) as sink:
                proc = subprocess.Popen(argv, stdout=sink, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, env=env,
                                        start_new_session=True)
            with open(self.cfg.riseup_relay_pid_file, "w") as fh:
                fh.write(str(proc.pid))
            os.chmod(self.cfg.riseup_relay_pid_file, 0o644)
        except OSError as exc:
            return False, f"cannot start riseup-socks: {exc}"
        for _ in range(40):
            time.sleep(0.25)
            if port_open(host, port):
                self.log(f"riseup: SOCKS5 relay up on {host}:{port}")
                return True, "relay up"
            if proc.poll() is not None:
                return False, f"riseup-socks exited rc={proc.returncode}"
        return False, "riseup-socks did not open its port"

    def status(self) -> dict:
        ok, detail = self.available()
        proxy = self.cfg.riseup_mode == "proxy"
        return {"available": ok, "binary": detail if ok else "",
                "mode": self.cfg.riseup_mode,
                "proxy_bin": self.cfg.riseup_proxy_bin,
                "tls_server_name": self.tls_name(),
                "missing": "" if ok else detail,
                "running": bool(self.pid()), "pid": self.pid(),
                "tun": "" if proxy else self.cfg.riseup_iface,
                "tun_ip": "" if proxy else self.tun_ip(),
                "tun_ready": False if proxy else self.tun_ready(),
                "socks": f"{self.cfg.riseup_socks_host}:{self.cfg.riseup_socks_port}",
                "socks_open": port_open(self.cfg.riseup_socks_host,
                                        self.cfg.riseup_socks_port),
                "relay_pid": self.relay_pid(),
                "config": self.cfg.riseup_config,
                "last_lines": self._log_tail(5)}


def cmd_riseup_socks(args, cfg: Config, log: Log) -> int:
    listen = args.listen or f"{cfg.riseup_socks_host}:{cfg.riseup_socks_port}"
    host, _, port = listen.rpartition(":")
    return run_riseup_socks(host or "127.0.0.1", int(port or 0),
                            args.iface or cfg.riseup_iface,
                            args.tun_ip or cfg.riseup_tun_ip,
                            args.dns or cfg.riseup_dns, log=log,
                            allow_unbound=bool(args.allow_unbound))


def _own_path(path: str, directory: bool = False) -> None:
    """Create a state path and hand it to the installing user (v2.3.1 rules).

    A root supervisor creates these; an unprivileged `ouc hop`/`run` must still
    be able to read them, and `ouc config` must not hit PermissionError.
    """
    try:
        if directory:
            mkdirp(path, 0o755)
        else:
            mkdirp(os.path.dirname(path) or ".", 0o755)
    except OSError:
        return
    uid = os.environ.get("SUDO_UID")
    gid = os.environ.get("SUDO_GID")
    if os.geteuid() == 0 and uid and gid:
        try:
            os.chown(path, int(uid), int(gid))
            os.chmod(path, 0o775 if directory else 0o644)
        except OSError:
            pass


def host_direct_ip(cfg: Config) -> str:
    """The machine's own public address, bypassing every proxy.

    This is the leak guard for §3: a VPN egress that equals this value means no
    tunnel carried the traffic, so the "new block" is the host itself.
    """
    seam = os.environ.get("OUC_HOST_DIRECT_IP")
    if seam is not None:
        return seam.strip()      # test seam, same style as OUC_PROBE_CMD
    if cfg.probe_cmd:
        return ""
    try:
        p = subprocess.run(["curl", "-s", "-m", "8", "--noproxy", "*",
                            cfg.probe_url], capture_output=True, text=True,
                           timeout=15)
        return (p.stdout or "").strip() if p.returncode == 0 else ""
    except Exception:
        return ""


def choose_backend(cfg: Config, state: "State", requested: str = "",
                   log: "Log | None" = None) -> str:
    """Which backend should serve the next rotation.

    Order of authority: explicit request > OUC_BACKEND_MODE > the ladder.
    The ladder is WARP -> Psiphon -> Riseup. `auto` stays on a fallback while
    it is the active backend and its cycle/TTL is still open, then probes WARP
    again once the burned blocks have had time to replenish.
    """
    want = (requested or "").lower()
    if want in BACKENDS:
        return want
    if cfg.backend_mode in BACKENDS:
        return cfg.backend_mode
    st = state.load() if hasattr(state, "load") else dict(state or {})
    active = st.get("active_backend") or BACKEND_WARP
    if active == BACKEND_RISEUP:
        riseup = Riseup(cfg, log)
        ok, _why = riseup.available()
        if not ok:
            return BACKEND_WARP
        since = int(st.get("fallback_activated_at") or 0)
        aged_out = not since or (now() - since) >= cfg.blacklist_ttl
        gateways = riseup.gateways(refresh=False)
        visited = st.get("riseup_cycle_visited")
        visited = set(visited) if isinstance(visited, list) else set()
        done = bool(gateways) and all(g["host"] in visited for g in gateways)
        if aged_out or done:
            if log:
                log("backend: the Riseup cycle/TTL is complete — probing WARP "
                    "again" if done else
                    "backend: the WARP blacklist window has elapsed — probing "
                    "WARP again before using Riseup")
            return BACKEND_WARP
        return BACKEND_RISEUP
    if active != BACKEND_PSIPHON:
        return BACKEND_WARP
    psiphon = Psiphon(cfg, log)
    ok, why = psiphon.available()
    if not ok:
        riseup = Riseup(cfg, log)
        r_ok, _r_why = riseup.available()
        return BACKEND_RISEUP if r_ok else BACKEND_WARP
    since = int(st.get("fallback_activated_at") or 0)
    aged_out = not since or (now() - since) >= cfg.blacklist_ttl
    regions = set(cfg.psiphon_regions or [])
    visited = st.get("psiphon_cycle_visited")
    visited = set(visited) if isinstance(visited, list) else set()
    regions_done = bool(regions) and regions.issubset(visited)
    if aged_out or regions_done:
        if log:
            log("backend: the WARP blacklist window has elapsed — probing WARP "
                "again before using Psiphon" if aged_out else
                "backend: every Psiphon region has been cycled — probing WARP")
        return BACKEND_WARP
    return BACKEND_PSIPHON


def _bridge_socks_for(cfg: Config, backend: str) -> int:
    """The SOCKS port the bridge must use for a given backend."""
    if backend == BACKEND_PSIPHON:
        return cfg.psiphon_socks_port
    if backend == BACKEND_RISEUP:
        return cfg.riseup_socks_port
    return cfg.proxy_socks_port


def _clear_warp_tun_for_psiphon(cfg: Config, state: "State", log: Log,
                                warp: "Warp | None" = None) -> bool:
    """Take WARP's TUN device down so a Psiphon probe measures Psiphon.

    This has to happen *before* the probe, not after it succeeds: with WARP's
    default route in place the tunnel core's own dial-outs leave through WARP,
    so every region reports the host's own address and the controller rightly
    refuses to call any of them a rotation. Measured live: DE, NL and CA all
    returned the host's WARP IPv6 in one run, and escalation could never
    succeed in tunnel mode. Returns True if WARP is (now) out of the way.
    """
    if cfg.proxy_mode:
        return False
    # Order matters: switch the guard to its owner-scoped dialect *first*. The
    # tunnel-dialect rules scope egress to WARP's interface, so a Psiphon probe
    # launched under them measures nothing at all — measured live as
    # `psiphon@DE=-` (empty egress) with the core logging "shutdown by
    # controller" a second later. The long-running supervisor has always done
    # this in enforce_firewall(); a one-shot `ouc hop` never did, so a
    # command-line escalation dialled into a guard that blocked its relays.
    if cfg.kill_switch and not cfg.proxy_mode:
        try:
            fw = Firewall(cfg, log, state)
            if fw.installed() and fw.mode() != GUARD_PROXY:
                if fw.install(GUARD_PROXY):
                    log("kill-switch switched to proxy-compatible mode so the "
                        "Psiphon tunnel core can dial out (egress scoped to the "
                        "account that runs opencode)")
                    state.update(guard_mode=GUARD_PROXY)
        except Exception as exc:
            log(f"kill-switch: could not switch to proxy mode ({exc})", "WARN")
    # Lift the IPv6 pin before anything is probed. §2 says the pin goes when
    # the fallback starts, and "starts" means *before* the first probe: the pin
    # sends opencode's API host to a WARP IPv6 address, so with WARP's TUN down
    # every verification inside the rotation connected to an address that no
    # longer exists — measured live as ECONNREFUSED from opencode, which reads
    # exactly like a Psiphon failure and is nothing of the sort.
    if cfg.pin:
        try:
            pinner = Pinner(cfg, log, state)
            if pinner.status().get("installed"):
                pinner.remove()
                state.update(pin_lifted_for_backend=BACKEND_PSIPHON)
                log("pin: lifted the IPv6 /etc/hosts pin before the fallback "
                    "probe — it points at WARP, which is being taken down",
                    "WARN")
        except Exception as exc:
            log(f"pin: could not lift the pin for Psiphon ({exc})", "WARN")
    st = state.load()
    if st.get("warp_tun_down_for_fallback"):
        return True
    try:
        W = warp or Warp(cfg, log)
        if not W.connected() and not tun_exists(cfg.tun_iface):
            state.update(warp_tun_down_for_fallback=True)
            return True
        # `mode proxy` instead of `disconnect`: it removes WARP's TUN device —
        # which is the thing standing between Psiphon and the internet — while
        # leaving warp-svc and its DNS resolver running. A plain disconnect took
        # the resolver with it and every name lookup inside the fallback failed
        # (EAI_AGAIN for opencode.ai on a real runner), so the tunnel was fine
        # and nothing could be reached through it.
        rc, out = W._run("mode", "proxy", timeout=15)
        for _ in range(10):          # let the kernel drop the interface
            if not tun_exists(cfg.tun_iface):
                break
            time.sleep(0.5)
        if tun_exists(cfg.tun_iface):
            # `warp-cli` can report success while the interface is still up
            # (or another WARP instance owns it). Marking it down anyway made
            # the fallback probe measure WARP's route and the return leg think
            # it had already restored a tunnel that never left.
            log(f"tunnel: WARP's TUN ({cfg.tun_iface}) is still present after "
                f"mode proxy (rc={rc}: {out[:120]!r}) — refusing to call it down",
                "WARN")
            return False
        state.update(warp_mode_saved_for_fallback=True)
    except Exception as exc:
        log(f"tunnel: could not take WARP down for the fallback ({exc})", "WARN")
        return False
    state.update(warp_tun_down_for_fallback=True)
    log("tunnel: took WARP's TUN down (mode proxy, resolver left up) so Psiphon "
        "can dial out directly — with it up, every exit measures the host's own "
        "address and no rotation would be real", "WARN")
    return True


def _restore_warp_tun(cfg: Config, state: "State", log: Log,
                      warp: "Warp | None" = None, why: str = "") -> None:
    """Bring WARP's TUN back up and say honestly why it went down.

    Called from two very different places — the return leg of a *successful*
    fallback, and the cleanup after one that failed — so it takes the reason
    rather than asserting one. (It used to say "the fallback attempt did not
    take" on the success path too, which is the kind of log line that teaches
    an operator to stop reading the logs.)
    """
    if cfg.proxy_mode or not state.load().get("warp_tun_down_for_fallback"):
        return
    try:
        # Tunnel first, guard second. Arming a tunnel-dialect guard while the
        # tunnel is still a proxy-mode daemon with no interface makes it
        # (correctly) degrade itself to "off", and nothing re-armed it
        # afterwards — a live return leg ended with the host unprotected and
        # guard_mode=off despite the pin being back.
        W = warp or Warp(cfg, log)
        if state.load().get("warp_mode_saved_for_fallback"):
            W.mode_warp()          # back to TUN mode, this deployment's shape
        W.connect()
        connected = False
        for _ in range(max(4, int(cfg.connect_wait / 2))):
            if W.connected():
                connected = True
                break
            time.sleep(2)
        if not connected:
            # Do not clear the flag or re-arm the guard on an unproven tunnel:
            # that is how a return leg ends with a tunnel-dialect guard and no
            # tunnel, i.e. a host with no internet at all.
            log("tunnel: WARP did not come back up — leaving the guard lifted "
                "and the fallback route in place", "WARN")
            return
        state.update(warp_mode_saved_for_fallback=False)
        if cfg.kill_switch:
            fw = Firewall(cfg, log, state)
            if fw.mode() != GUARD_TUNNEL or not fw.installed():
                if fw.install(GUARD_TUNNEL):
                    log("kill-switch re-armed in tunnel mode for the WARP backend")
        if cfg.pin and state.load().get("pin_lifted_for_backend"):
            if Pinner(cfg, log, state).install():
                state.update(pin_lifted_for_backend="")
                log("pin: re-installed the IPv6 pin for the WARP tunnel")
        log(f"tunnel: WARP is back up — {why or 'the Psiphon episode is over'}")
    except Exception as exc:
        log(f"tunnel: could not bring WARP back up ({exc})", "WARN")
        return
    state.update(warp_tun_down_for_fallback=False)


def _activate_backend(cfg: Config, state: "State", log: Log, backend: str,
                      pinner: "Pinner | None" = None,
                      warp: "Warp | None" = None) -> None:
    """Point the bridge and the pin at the backend that is now carrying traffic.

    In tunnel mode this also has to move WARP itself out of the way. Measured
    on a real root runner: with WARP's TUN device up, every Psiphon region
    reported the *same* egress as the host — because all traffic, including the
    tunnel core's own dial-outs, still went through WARP's interface. The
    controller correctly refused to call that a rotation ("egress equals the
    host's own address") and the escalation could never succeed. A fallback
    that only changes the port the bridge points at is not a fallback.
    """
    st = state.load()
    port = _bridge_socks_for(cfg, backend)
    host = _bridge_socks_host_for(cfg, backend)
    fields = {"active_backend": backend, "active_socks_port": port,
              "active_socks_host": host,
              "route_generation": _next_route_generation(st)}
    if backend == BACKEND_PSIPHON:
        # The normal path has already done this before probing (it has to: with
        # WARP's TUN up every exit measures the host's own address). This is the
        # belt-and-braces call for activations that arrived another way — one
        # implementation, one log line, no double disconnect.
        if not cfg.proxy_mode and not st.get("warp_tun_down_for_fallback"):
            _clear_warp_tun_for_psiphon(cfg, state, log, warp)
            st = state.load()
        if not int(st.get("fallback_activated_at") or 0):
            fields["fallback_activated_at"] = now()
        # Psiphon exits are IPv4. An IPv6 /etc/hosts pin would send opencode
        # down a path the fallback cannot carry, so it must be lifted.
        if cfg.pin and pinner is not None:
            try:
                status = pinner.status()
                if status.get("installed"):
                    pinner.remove()
                    fields["pin_lifted_for_backend"] = BACKEND_PSIPHON
                    log("pin: lifted the IPv6 /etc/hosts pin — Psiphon exits are "
                        "IPv4, so the pin would break the fallback path", "WARN")
            except Exception as exc:
                log(f"pin: could not lift the pin for Psiphon ({exc})", "WARN")
    elif backend == BACKEND_RISEUP:
        if not int(st.get("fallback_activated_at") or 0):
            fields["fallback_activated_at"] = now()
        # The verified Riseup exit is IPv4; the IPv6 pin points at WARP.
        if cfg.pin and pinner is not None:
            try:
                if pinner.status().get("installed"):
                    pinner.remove()
                    fields["pin_lifted_for_backend"] = BACKEND_RISEUP
                    log("pin: lifted the IPv6 pin — the Riseup exit is IPv4",
                        "WARN")
            except Exception as exc:
                log(f"pin: could not lift the pin for Riseup ({exc})", "WARN")
    elif backend == BACKEND_WARP:
        if not cfg.proxy_mode and st.get("warp_tun_down_for_fallback"):
            try:
                W = warp or Warp(cfg, log)
                W.connect()
                connected = False
                for _ in range(max(4, int(cfg.connect_wait / 2))):
                    if W.connected():
                        connected = True
                        break
                    time.sleep(2)
                if not connected:
                    log("tunnel: WARP is not connected — refusing to point the "
                        "route at it", "WARN")
                    return
                fields["warp_tun_down_for_fallback"] = False
                fields["warp_mode_saved_for_fallback"] = False
                log("tunnel: brought WARP back up for the WARP backend")
            except Exception as exc:
                log(f"tunnel: could not bring WARP back up ({exc})", "WARN")
                return
        fields.update({"fallback_activated_at": 0, "warp_fail_streak": 0,
                       "psiphon_cycle_visited": [], "psiphon_cycle_count": 0,
                       "riseup_cycle_visited": [], "riseup_cycle_count": 0})
        if cfg.pin and not cfg.proxy_mode and st.get("pin_lifted_for_backend"):
            try:
                if pinner is not None:
                    pinner.install()
                fields["pin_lifted_for_backend"] = ""
                log("pin: re-installed the IPv6 pin for the WARP tunnel")
            except Exception:
                pass
    state.update(**fields)
    if cfg.proxy_mode or backend in (BACKEND_PSIPHON, BACKEND_RISEUP):
        # A non-WARP backend is only reachable through the bridge, and proxy
        # mode always needs it. Tunnel-mode WARP does not.
        Bridge(cfg, log).ensure(needed=True)


def _rotate_psiphon(cfg: Config, log: Log, state: State, why: str,
                    region: str = "") -> dict:
    """Rotate the fallback backend and prove it with a real request."""
    t0 = time.monotonic()
    result: dict = {"ok": False, "old": "", "new": "", "duration": 0.0, "why": why,
                    "error": "", "degraded": False, "how": "", "verified": False,
                    "attempts": [], "backend": BACKEND_PSIPHON, "region": ""}
    backend_before = ""
    psiphon = Psiphon(cfg, log)
    lock = StateLock(cfg.rotation_lock, blocking=False, fix_mode=False)
    try:
        lock.__enter__()
    except (BlockingIOError, StateLockError) as exc:
        result["error"] = ("rotation already in progress"
                           if isinstance(exc, BlockingIOError) else str(exc))
        return result
    try:
        ok, detail = psiphon.available()
        if not ok:
            raise PsiphonError(detail)
        _wait_rotation_spacing(cfg, log, state)
        st = state.load()
        # Capture the real previous backend *before* any tentative route write.
        # The old code read it after setting active_backend=psiphon, so the
        # recorded value was always psiphon and a failed escalation could
        # "restore" the dead tunnel it had just stopped.
        backend_before = (st.get("active_backend") or BACKEND_WARP)
        old = (probe_egress(cfg) or "").strip()
        result["old"] = old
        old_block = norm_block(old)
        spent = _spent_blocks(cfg, state)
        direct = host_direct_ip(cfg)
        regions = cfg.psiphon_regions or ["US"]
        index = int(st.get("psiphon_region_index") or 0)
        order = [region] if region else []
        order += [regions[(index + i) % len(regions)] for i in range(len(regions))]
        seen_regions = list(dict.fromkeys(regions))
        seen: list = []
        # The budget is per-attempt, not for the whole search. A default of 45s
        # covered exactly one attempt — and one *walled* exit costs about 40s to
        # prove honestly — so a rotation that met a single bad exit reported "no
        # working Psiphon exit right now" having asked one of eleven regions.
        # Scaling by the region list keeps §3.5's guarantee (no tight loop, a
        # hard bound) while letting the ladder actually walk the ladder.
        per_region = max(cfg.psiphon_start_wait * 2, cfg.rotation_timeout)
        budget = per_region * max(1, len(seen_regions))
        for candidate_region in order:
            if candidate_region in seen:
                continue
            seen.append(candidate_region)
            if time.monotonic() - t0 > budget:
                log(f"psiphon: rotation budget of {int(budget)}s exhausted after "
                    f"{len(seen)} of {len(seen_regions)} regions — reporting what "
                    f"we measured rather than what we hoped", "WARN")
                break
            entry = {"how": f"psiphon@{candidate_region}", "block": "", "accepted": False}
            result["attempts"].append(entry)
            ok, detail = psiphon.start(candidate_region)
            if not ok and _bootstrap_failure(detail) and not entry.get("retried"):
                # Measured live on a fresh runner: the first launch of a cold
                # tunnel core spends more than the start budget fetching its
                # server list ("untunneled DSL fetch failed", or no Tunnels
                # notice at all). Failing the region on that evidence alone
                # reports a provider problem that does not exist. One retry of
                # the same region, with a longer budget, is the honest test.
                entry["retried"] = True
                longer = min(180, max(90, int(cfg.psiphon_start_wait) * 2))
                log(f"psiphon {candidate_region}: {detail} — cold bootstrap, "
                    f"retrying the same region with a {longer}s budget", "WARN")
                ok, detail = psiphon.start(candidate_region, wait=longer)
            if not ok:
                entry["reason"] = detail
                log(f"psiphon {candidate_region}: {detail}", "WARN")
                continue
            result["region"] = candidate_region
            # The bridge must follow the backend before the probe means anything.
            state.update(active_backend=BACKEND_PSIPHON,
                         active_socks_host="127.0.0.1",
                         active_socks_port=cfg.psiphon_socks_port)
            Bridge(cfg, log).ensure(needed=True)
            cand = ""
            # Through the bridge, because that is the path we are proposing to
            # hand traffic to. A direct probe here measures the host and calls
            # the result a fallback.
            via = f"http://127.0.0.1:{cfg.proxy_http_port}"
            for _ in range(20):
                cand = (probe_egress(cfg, proxy_url=via, strict=True) or "").strip()
                if cand:
                    break
                time.sleep(0.5)
            entry["block"] = norm_block(cand)
            if not cand:
                entry["reason"] = "no egress through the psiphon tunnel"
                log("psiphon: tunnel up but no egress through the bridge", "WARN")
                continue
            if direct and cand == direct:
                entry["reason"] = "egress equals the host's own address"
                log("psiphon: LEAK — the probe returned the host's own address; "
                    "refusing to count this as a rotation", "SECURITY")
                continue
            if not entry["block"].endswith("/32"):
                entry["reason"] = "Psiphon egress is not a valid IPv4 /32"
                continue
            previous_visits = st.get("psiphon_cycle_visited")
            previous_visits = set(previous_visits) if isinstance(previous_visits, list) else set()
            pass_two = (int(st.get("psiphon_cycle_count") or 0) > 0 or
                        candidate_region in previous_visits)
            if (pass_two and entry["block"].endswith("/32") and
                    (entry["block"] in spent or entry["block"] == old_block)):
                entry["cache_bust"] = True
                entry["duplicate_block"] = entry["block"]
                log(f"psiphon: duplicate {entry['block']} on a later pass; "
                    f"trying one clean bootstrap for {candidate_region}", "WARN")
                ok, detail = psiphon.rebootstrap(candidate_region)
                entry["cache_bust_connected"] = bool(ok)
                entry["cache_bust_detail"] = detail
                if not ok:
                    entry["reason"] = detail
                    # If restoration failed, never start another region over a
                    # partially recovered datastore. Keep the original backup
                    # intact and propagate the precise failure to last_error.
                    data_path = getattr(cfg, "psiphon_data", "")
                    if data_path and os.path.lexists(data_path + ".ouc-cache-backup"):
                        raise PsiphonError(detail)
                    continue
                cand = ""
                for _ in range(20):
                    cand = (probe_egress(cfg, proxy_url=via, strict=True) or "").strip()
                    if cand:
                        break
                    time.sleep(0.5)
                entry["block"] = norm_block(cand)
                if (not cand or not entry["block"].endswith("/32") or
                        (direct and cand == direct)):
                    entry["reason"] = "clean bootstrap has no safe IPv4 egress"
                    continue
            if entry["block"] == old_block:
                entry["reason"] = "same block"
                log(f"psiphon: still on {entry['block']} — asking again", "WARN")
                continue
            if entry["block"] in spent:
                entry["reason"] = "already exhausted"
                log(f"psiphon: {entry['block']} is in our spent list — trying "
                    "another region", "WARN")
                continue
            v = verify_request(cfg, log)
            entry["verify"] = v
            if v.get("walled"):
                entry["reason"] = "verification hit the quota wall"
                log(f"psiphon: {entry['block']} did not restore the quota "
                    f"({v.get('detail')}) — trying another region", "WARN")
                continue
            if v.get("ok"):
                result["verified"] = True
            elif v.get("ran"):
                entry["reason"] = f"could not be confirmed: {v.get('detail')}"
                result["failure_class"] = v.get("failure_class") or "unknown"
                raise PsiphonError(entry["reason"])
            entry["accepted"] = True
            result.update(new=cand, how=entry["how"], ok=True)
            break

        if not result["ok"]:
            tried = ", ".join(f"{a['how']}={a['block'] or '-'} ({a.get('reason', '')})"
                              for a in result["attempts"]) or "nothing"
            raise PsiphonError(f"no working Psiphon exit right now [{tried}]")

        # --- success: record it exactly like a WARP rotation -----------------
        entries, ts_map = blacklist_state(cfg, state, old_block)
        st = state.load()
        # Continue after the region actually accepted, not merely the first
        # attempted region. Preserve visits across commands; a modulo index
        # alone cannot represent a completed pass.
        accepted_region = result.get("region")
        next_index = ((regions.index(accepted_region) + 1) % len(regions)
                      if accepted_region in regions else (index + 1) % len(regions))
        prior = st.get("psiphon_cycle_visited")
        visited = set(prior) if isinstance(prior, list) else set()
        visited.update(r for r in seen if r in regions)
        result["duration"] = round(time.monotonic() - t0, 2)
        state.update(
            blacklist=entries, blacklist_ts=ts_map, current=result["new"],
            psiphon_cycle_visited=[r for r in dict.fromkeys(regions) if r in visited],
            hops=int(st.get("hops", 0)) + 1, last_hop=now(),
            pending_wall=False, pending_since=0, last_error="", degraded=False,
            active_backend=BACKEND_PSIPHON,
            active_socks_host="127.0.0.1",
            active_socks_port=cfg.psiphon_socks_port,
            route_generation=_next_route_generation(st),
            backend_before_fallback=(backend_before
                                     if backend_before != BACKEND_PSIPHON else ""),
            fallback_activated_at=int(st.get("fallback_activated_at") or 0) or now(),
            psiphon_region_index=next_index,
            psiphon_rotations=int(st.get("psiphon_rotations") or 0) + 1,
            pin_lifted_for_backend=(BACKEND_PSIPHON if cfg.pin else
                                    st.get("pin_lifted_for_backend", "")),
            last_rotation=result)
        if cfg.pin:
            try:
                pinner = Pinner(cfg, log, state)
                if pinner.status().get("installed"):
                    pinner.remove()
            except Exception:
                pass
        _activate_backend(cfg, state, log, BACKEND_PSIPHON)
        if backend_before == BACKEND_RISEUP:
            # The fallback we left is no longer the route; do not keep a
            # second tunnel holding its SOCKS port.
            try:
                Riseup(cfg, log).stop()
            except Exception:
                pass
        if cfg.kill_switch and not cfg.proxy_mode:
            fw = Firewall(cfg, log, state)
            if fw.install(GUARD_PROXY):
                log("kill-switch switched to proxy-compatible mode: egress is "
                    "scoped by owner, so Psiphon can dial out and opencode "
                    "cannot bypass it")
            else:
                log("kill-switch stayed off for the Psiphon fallback — the "
                    "machine keeps its internet and the real IP may be visible",
                    "SECURITY")
        log(f"rotation done in {result['duration']}s via {result['how']} "
            f"(fallback backend): {old_block or '?'} -> {norm_block(result['new'])}"
            + ("" if not result["verified"] else " (verified with a real request)"))
        return result
    except (PsiphonError, RotationError) as exc:
        result["error"] = str(exc)
    except Exception as exc:
        result["error"] = f"unexpected: {exc}"
        try:
            log(f"psiphon rotation raised {type(exc).__name__}: {exc}\n"
                + traceback.format_exc(), "ERROR")
        except Exception:
            pass
    finally:
        result["duration"] = round(time.monotonic() - t0, 2)
        if not result["ok"]:
            # Remember attempted regions even when the entire pass fails;
            # otherwise every retry looks like pass one forever.
            try:
                progress = state.load().get("psiphon_cycle_visited")
                progress = set(progress) if isinstance(progress, list) else set()
                progress.update(r for r in locals().get("seen", [])
                                if r in (cfg.psiphon_regions or []))
                state.update(psiphon_cycle_visited=[r for r in dict.fromkeys(cfg.psiphon_regions or [])
                                                   if r in progress])
            except Exception:
                pass
            log(f"psiphon rotation FAILED after {result['duration']}s: "
                f"{result['error']}", "ERROR")
            # A failed escalation must hand the machine back in a state we can
            # describe. Two things were wrong when every region was walled:
            # the last tunnel kept running (holding the SOCKS port and the
            # "zero orphans" promise) and active_backend still said Psiphon,
            # so `ouc status` described traffic that was not moving.
            try:
                psiphon_cleanup = Psiphon(cfg, log)
                if psiphon_cleanup.pid():
                    psiphon_cleanup.stop()
                    log("psiphon: stopped the failed fallback tunnel", "WARN")
            except Exception:
                pass
            try:
                st = state.load()
                previous = (backend_before
                            or st.get("backend_before_fallback")
                            or BACKEND_WARP)
                if previous == BACKEND_PSIPHON:
                    # We just stopped the Psiphon tunnel. Pointing state back at
                    # its now-dead SOCKS port is not a restoration.
                    previous = BACKEND_WARP
                if previous == BACKEND_RISEUP:
                    try:
                        if not Riseup(cfg, log).connected():
                            previous = BACKEND_WARP
                    except Exception:
                        previous = BACKEND_WARP
                state.update(active_backend=previous,
                             active_socks_host=_bridge_socks_host_for(cfg, previous),
                             active_socks_port=_bridge_socks_for(cfg, previous),
                             route_generation=_next_route_generation(st),
                             backend_after_failed_fallback=previous,
                             last_error=result["error"], last_rotation=result)
                if cfg.proxy_mode or previous != BACKEND_WARP:
                    Bridge(cfg, log).ensure(needed=True)
            except Exception:
                pass
        try:
            lock.__exit__(None, None, None)
        except Exception:
            pass
    return result


def _rotate_riseup(cfg: Config, log: Log, state: State, why: str) -> dict:
    """Rotate the third backend and prove the exit with a real request."""
    t0 = time.monotonic()
    result: dict = {"ok": False, "old": "", "new": "", "duration": 0.0,
                    "why": why, "error": "", "degraded": False, "how": "",
                    "verified": False, "attempts": [], "backend": BACKEND_RISEUP,
                    "gateway": "", "location": ""}
    backend_before = ""
    riseup = Riseup(cfg, log)
    lock = StateLock(cfg.rotation_lock, blocking=False, fix_mode=False)
    try:
        lock.__enter__()
    except (BlockingIOError, StateLockError) as exc:
        result["error"] = ("rotation already in progress"
                           if isinstance(exc, BlockingIOError) else str(exc))
        return result
    try:
        ok, detail = riseup.available()
        if not ok:
            raise RiseupError(detail)
        if os.geteuid() != 0 and cfg.riseup_mode != "proxy":
            raise RiseupError(
                "Riseup TUN mode needs root to create a TUN device; use the "
                "bundled userspace proxy (OUC_RISEUP_MODE=proxy) or set "
                "OUC_RISEUP_PROXY_BIN to an equivalent helper")
        _wait_rotation_spacing(cfg, log, state)
        st = state.load()
        backend_before = (st.get("active_backend") or BACKEND_WARP)
        ok, detail = riseup.prepare(allow_fetch=True)
        if not ok:
            raise RiseupError(detail)
        gateways = riseup.gateways()
        if not gateways:
            raise RiseupError("Riseup returned no usable OpenVPN gateway")
        old = (probe_egress(cfg) or "").strip()
        result["old"] = old
        old_block = norm_block(old)
        spent = _spent_blocks(cfg, state)
        direct = host_direct_ip(cfg)
        direct_block = norm_block(direct)
        index = int(st.get("riseup_gateway_index") or 0) % len(gateways)
        order = [gateways[(index + i) % len(gateways)]
                 for i in range(len(gateways))]
        visited = st.get("riseup_cycle_visited")
        visited = set(visited) if isinstance(visited, list) else set()
        seen: list[str] = []
        via = f"http://127.0.0.1:{cfg.proxy_http_port}"
        for gw in order:
            if gw["host"] in seen:
                continue
            seen.append(gw["host"])
            entry = {"how": f"riseup@{gw.get('location') or gw['host']}",
                     "block": "", "accepted": False, "gateway": gw["host"],
                     "ip": gw.get("ip", ""), "port": gw.get("port", "")}
            result["attempts"].append(entry)
            ok, detail = riseup.start(gw)
            if not ok:
                entry["reason"] = detail
                log(f"riseup {gw['host']}: {detail}", "WARN")
                continue
            ok, detail = riseup.ensure_relay()
            if not ok:
                entry["reason"] = detail
                log(f"riseup {gw['host']}: {detail}", "WARN")
                riseup.stop()
                continue
            result["gateway"] = gw["host"]
            result["location"] = gw.get("location", "")
            state.update(active_backend=BACKEND_RISEUP,
                         active_socks_host=cfg.riseup_socks_host,
                         active_socks_port=cfg.riseup_socks_port,
                         riseup_gateway=gw["host"],
                         riseup_gateway_ip=gw.get("ip", ""),
                         riseup_gateway_port=gw.get("port", ""))
            Bridge(cfg, log).ensure(needed=True)
            cand = ""
            for _ in range(20):
                cand = (probe_egress(cfg, proxy_url=via, strict=True) or "").strip()
                if cand:
                    break
                time.sleep(0.5)
            entry["block"] = norm_block(cand)
            if not cand:
                entry["reason"] = "no egress through the Riseup tunnel"
                log("riseup: tunnel up but no egress through the bridge", "WARN")
                continue
            if direct and (cand == direct or entry["block"] == direct_block):
                entry["reason"] = "egress equals the host's own address"
                log("riseup: LEAK — the probe returned the host's own address; "
                    "refusing to count this as a rotation", "SECURITY")
                continue
            if not entry["block"]:
                entry["reason"] = "Riseup egress is not a usable address"
                continue
            if entry["block"] == old_block:
                entry["reason"] = "same block"
                log(f"riseup: still on {entry['block']} — asking again", "WARN")
                continue
            if entry["block"] in spent:
                entry["reason"] = "already exhausted"
                log(f"riseup: {entry['block']} is in our spent list — trying "
                    "another gateway", "WARN")
                continue
            v = verify_request(cfg, log)
            entry["verify"] = v
            if v.get("walled"):
                entry["reason"] = "verification hit the quota wall"
                log(f"riseup: {entry['block']} did not restore the quota "
                    f"({v.get('detail')}) — trying another gateway", "WARN")
                continue
            if v.get("ok"):
                result["verified"] = True
            elif v.get("ran"):
                entry["reason"] = f"could not be confirmed: {v.get('detail')}"
                result["failure_class"] = v.get("failure_class") or "unknown"
                raise RiseupError(entry["reason"])
            entry["accepted"] = True
            result.update(new=cand, how=entry["how"], ok=True)
            break

        if not result["ok"]:
            tried = ", ".join(f"{a['how']}={a['block'] or '-'} "
                              f"({a.get('reason', '')})"
                              for a in result["attempts"]) or "nothing"
            raise RiseupError(f"no working Riseup exit right now [{tried}]")

        st = state.load()
        blacklist, ts_map = blacklist_state(cfg, state, old_block)
        accepted = result.get("gateway") or ""
        try:
            next_index = ([g["host"] for g in gateways].index(accepted) + 1) \
                % len(gateways)
        except ValueError:
            next_index = (index + 1) % len(gateways)
        visited.update(g["host"] for g in gateways if g["host"] in seen)
        result["duration"] = round(time.monotonic() - t0, 2)
        state.update(
            blacklist=blacklist, blacklist_ts=ts_map, current=result["new"],
            hops=int(st.get("hops", 0)) + 1, last_hop=now(),
            pending_wall=False, pending_since=0, last_error="", degraded=False,
            active_backend=BACKEND_RISEUP,
            active_socks_host=cfg.riseup_socks_host,
            active_socks_port=cfg.riseup_socks_port,
            route_generation=_next_route_generation(st),
            backend_before_fallback=(backend_before
                                     if backend_before != BACKEND_RISEUP else ""),
            fallback_activated_at=int(st.get("fallback_activated_at") or 0) or now(),
            riseup_gateway=result.get("gateway", ""),
            riseup_gateway_ip=next((g["ip"] for g in gateways
                                    if g["host"] == accepted), ""),
            riseup_gateway_port=next((g["port"] for g in gateways
                                      if g["host"] == accepted), ""),
            riseup_gateway_index=next_index,
            riseup_cycle_visited=[g["host"] for g in gateways
                                  if g["host"] in visited],
            riseup_rotations=int(st.get("riseup_rotations") or 0) + 1,
            pin_lifted_for_backend=(BACKEND_RISEUP if cfg.pin else
                                    st.get("pin_lifted_for_backend", "")),
            last_rotation=result)
        _activate_backend(cfg, state, log, BACKEND_RISEUP)
        if backend_before == BACKEND_PSIPHON:
            # The fallback we left is no longer the route; do not keep a
            # second tunnel holding its SOCKS port.
            try:
                Psiphon(cfg, log).stop()
            except Exception:
                pass
        if cfg.kill_switch and not cfg.proxy_mode:
            fw = Firewall(cfg, log, state)
            # A userspace engine dials out over the host interface, so the
            # TUN-shaped Riseup guard would drop its gateway connection.
            guard = (GUARD_PROXY if cfg.riseup_mode == "proxy"
                     else GUARD_RISEUP)
            if fw.install(guard):
                if guard == GUARD_PROXY:
                    log("kill-switch armed for Riseup proxy mode: egress is "
                        "scoped to the account that runs opencode")
                else:
                    log("kill-switch armed for Riseup: egress is scoped to the "
                        "Riseup interface and its gateway")
            else:
                log("kill-switch stayed off for the Riseup backend — the real "
                    "IP may be visible", "SECURITY")
        log(f"rotation done in {result['duration']}s via {result['how']} "
            f"(Riseup): {old_block or '?'} -> {norm_block(result['new'])}"
            + ("" if not result["verified"] else " (verified with a real request)"))
        return result
    except (RiseupError, RotationError) as exc:
        result["error"] = str(exc)
    except Exception as exc:
        result["error"] = f"unexpected: {exc}"
        try:
            log(f"riseup rotation raised {type(exc).__name__}: {exc}\n"
                + traceback.format_exc(), "ERROR")
        except Exception:
            pass
    finally:
        result["duration"] = round(time.monotonic() - t0, 2)
        if not result["ok"]:
            try:
                riseup.stop()
            except Exception:
                pass
            try:
                st = state.load()
                previous = (backend_before
                            or st.get("backend_before_fallback")
                            or BACKEND_WARP)
                if previous == BACKEND_RISEUP:
                    previous = BACKEND_WARP
                if previous == BACKEND_PSIPHON:
                    ps = Psiphon(cfg, log)
                    if not (ps.pid() and ps.socks_open()):
                        previous = BACKEND_WARP
                state.update(active_backend=previous,
                             active_socks_host=_bridge_socks_host_for(cfg, previous),
                             active_socks_port=_bridge_socks_for(cfg, previous),
                             route_generation=_next_route_generation(st),
                             backend_after_failed_fallback=previous,
                             last_error=result["error"], last_rotation=result)
                if cfg.proxy_mode or previous != BACKEND_WARP:
                    Bridge(cfg, log).ensure(needed=True)
            except Exception:
                pass
            log(f"riseup rotation FAILED after {result['duration']}s: "
                f"{result['error']}", "ERROR")
        try:
            lock.__exit__(None, None, None)
        except Exception:
            pass
    return result


BOOTSTRAP_MARKERS = ("no tunnel within", "DSL fetch", "untunneled",
                     "openDataStore", "datastore", "server list")


def _bootstrap_failure(detail: str) -> bool:
    """Is this a cold-start failure rather than a verdict about the exit?

    A provider that refuses us answers with something about the exit (a
    handshake, a region, a quota). These markers are all about the tunnel core
    not being ready yet, and they were observed on a machine where the very
    next attempt produced a working tunnel in 8.1 s.
    """
    text = (detail or "").lower()
    return any(marker.lower() in text for marker in BOOTSTRAP_MARKERS)


def _spent_blocks(cfg: Config, state: State) -> set[str]:
    """Blocks burned recently enough that they are still rate-limited.

    Measured window is roughly 4 hours, so the default TTL is 4 h rather than a
    day: a block that has aged out is a legitimate candidate again.
    """
    st = state.load()
    out: set[str] = set()
    ts = st.get("blacklist_ts") or {}
    for b in st.get("blacklist") or []:
        nb = norm_block(b)
        if not nb:
            continue
        when = int(ts.get(nb) or ts.get(b) or 0)
        if when and now() - when >= cfg.blacklist_ttl:
            continue                        # old enough to be worth another try
        out.add(nb)
    return out


def blacklist_state(cfg: Config, state: "State", old_block: str = "",
                    with_ts: bool = True) -> tuple:
    """Read/prune/add the shared blacklist in one place.

    One list holds both key shapes, so a WARP /64 and a Psiphon /32 are skipped
    by the same rule and expire on the same 4-hour clock.
    """
    st = state.load()
    entries: list = []
    ts_map: dict = {}
    for b in st.get("blacklist") or []:
        nb = norm_block(b)
        if not nb or nb in entries:
            continue
        entries.append(nb)
        when = int((st.get("blacklist_ts") or {}).get(nb)
                   or (st.get("blacklist_ts") or {}).get(b) or 0)
        if when:
            ts_map[nb] = when
    if old_block:
        ob = norm_block(old_block)
        if ob and ob not in entries:
            entries.append(ob)
        if ob:
            ts_map[ob] = now()
    entries = entries[-200:]
    return (entries, ts_map) if with_ts else (entries, {})


def _wait_for_egress(cfg: Config, warp: "Warp", old64: str, t0: float) -> str:
    """Wait for the tunnel to come back with an IPv6 egress that differs."""
    deadline = time.monotonic() + min(cfg.connect_wait + cfg.egress_wait,
                                      max(8, cfg.rotation_timeout - (time.monotonic() - t0)))
    deadline = min(deadline, getattr(cfg, 'recovery_deadline', float('inf')))
    while time.monotonic() < deadline:
        time.sleep(min(1.5, max(0, deadline-time.monotonic())))
        if time.monotonic() >= deadline:
            break
        if not warp.connected():
            continue
        for _ in range(2):
            cand = probe_egress(cfg) or ipv6_egress(cfg)
            if norm64(cand):
                return cand
            time.sleep(1)
    return ""


def _rotate_gap(cfg: Config) -> int:
    """Seconds to leave between two rotations: 15-20 s by default.

    A rotation costs 0.7-11 s on its own, so this is a deliberate pause, not a
    cooldown gate: back-to-back rotations look mechanical to the other side.
    OUC_MIN_ROTATE_GAP=0 disables it (the test suite runs that way).
    """
    base = int(getattr(cfg, "min_rotate_gap", 15) or 0)
    if base <= 0:
        return 0
    jitter = int(getattr(cfg, "rotate_gap_jitter", 5) or 0)
    return base + (random.randint(0, jitter) if jitter > 0 else 0)


def _recovery_sleep(cfg: Config, seconds: float) -> None:
    """Persisted rotation pacing, bounded by a foreground recovery deadline."""
    deadline = getattr(cfg, 'recovery_deadline', None)
    if deadline is None:
        time.sleep(max(0, seconds))
        return
    left = deadline-time.monotonic()
    if left <= 0:
        raise RotationError('foreground recovery time budget expired')
    time.sleep(min(max(0, seconds), left))
    if time.monotonic() >= deadline:
        raise RotationError('foreground recovery time budget expired')


def _wait_rotation_spacing(cfg: Config, log: "Log", state: State) -> None:
    gap = _rotate_gap(cfg)
    try:
        st = state.load()
        last = int(st.get("last_rotate_ts") or 0)
        stamps = [int(x) for x in (st.get("rotate_stamps") or []) if str(x).isdigit()]
    except Exception:
        last, stamps = 0, []
    stamps = [t for t in stamps if now() - t < 3600]
    # optional hourly ceiling (default: none)
    if cfg.max_rotate_per_hour and len(stamps) >= cfg.max_rotate_per_hour:
        wait = 3600 - (now() - min(stamps))
        if wait > 0:
            log(f"rotation ceiling reached ({cfg.max_rotate_per_hour}/h) — "
                f"waiting {wait}s", "WARN")
            _recovery_sleep(cfg, wait)
    if gap and last:
        wait = gap - (now() - last)
        if wait > 0:
            log(f"rotation spacing: waiting {wait}s "
                f"(minimum {cfg.min_rotate_gap}-"
                f"{cfg.min_rotate_gap + cfg.rotate_gap_jitter}s between rotations)")
            _recovery_sleep(cfg, wait)


def _rotate_warp(cfg: Config, log: Log, state: State, why: str) -> dict:
    """Get a fresh IPv6 /64 that actually works, and prove it.

    Order (v2.1):
      1. make sure opencode is pinned to IPv6 — otherwise the rotation buys nothing
      2. fast path: `warp-cli tunnel rotate-keys` (2-4 s) and verify
      3. fallback: full re-registration (delete -> settle -> new) and verify
      4. give up gracefully: keep the tunnel up, stay online, say what happened

    "Success" now means a real request succeeded on the new block, not that the
    egress address changed — Cloudflare recycles /64s, so a different address is
    not the same thing as fresh quota.
    """
    t0 = time.monotonic()
    fw = Firewall(cfg, log, state)
    warp = Warp(cfg, log)
    pinner = Pinner(cfg, log, state)
    was_installed = False  # early probe errors must still reach lock cleanup
    result: dict = {"ok": False, "old": "", "new": "", "duration": 0.0, "why": why,
                    "error": "", "degraded": False, "how": "", "verified": False,
                    "attempts": []}

    lock = StateLock(cfg.rotation_lock, blocking=False, fix_mode=False)
    try:
        lock.__enter__()
    except (BlockingIOError, StateLockError) as exc:
        result["error"] = ("rotation already in progress" if isinstance(exc, BlockingIOError)
                           else str(exc))
        return result

    def try_candidate(how: str, cand: str, old64: str, spent: set[str]) -> bool:
        cand64 = norm64(cand)
        entry = {"how": how, "block": cand64, "accepted": False}
        result["attempts"].append(entry)
        if not cand64:
            entry["reason"] = "no IPv6 egress"
            log(f"{how}: no IPv6 egress after the change", "WARN")
            return False
        if cand64 == old64:
            entry["reason"] = "same /64"
            log(f"{how}: still on {cand64} — asking again", "WARN")
            return False
        if cand64 in spent:
            entry["reason"] = "already exhausted"
            log(f"{how}: {cand64} is in our spent list (already exhausted) — "
                "trying again", "WARN")
            return False
        v = verify_request(cfg, log)
        entry["verify"] = v
        if v.get("walled"):
            entry["reason"] = "verification hit the quota wall"
            log(f"{how}: {cand64} did not restore the quota "
                f"({v.get('detail')}) — rotating again", "WARN")
            return False
        if v.get("ok"):
            result["verified"] = True
        elif v.get("ran"):
            entry['reason'] = f"could not be confirmed: {v.get('detail')}"
            result['failure_class'] = v.get('failure_class') or 'unknown'
            # A timeout/rate/network/auth error does not prove spent quota.
            # Keep the connected candidate, but stop further registration.
            raise RotationError(entry['reason'])
        else:
            log(f"{how}: {cand64} accepted without a verification request "
                f"({v.get('detail')})", "INFO")
        result["new"] = cand
        result["how"] = how
        result["ok"] = True
        entry["accepted"] = True
        return True

    try:
        _wait_rotation_spacing(cfg, log, state)
        if getattr(cfg, 'recovery_deadline', None) is not None and time.monotonic() >= cfg.recovery_deadline:
            raise RotationError('foreground recovery time budget expired before rotation')
        try:
            st = state.load()
            stamps = [int(x) for x in (st.get("rotate_stamps") or []) if str(x).isdigit()]
            stamps = [t for t in stamps if now() - t < 3600] + [now()]
            state.update(last_rotate_ts=now(), rotate_stamps=stamps[-200:])
        except Exception:
            pass
        if cfg.proxy_mode:
            warp.mode_warp()               # proxy mode must be the active one
            if not warp.connected():
                warp.connect()
                for _ in range(max(4, int(cfg.connect_wait / 2))):
                    if warp.connected():
                        break
                    time.sleep(2)
            Bridge(cfg, log).ensure(needed=True)  # a rotation is invisible without it
        old = probe_egress(cfg)
        old64 = norm64(old)
        result["old"] = old
        log(f"rotation start ({why}); egress={old or 'unreachable'}")

        # 0. the whole point of rotating a /64 is that opencode uses IPv6
        if cfg.pin and not cfg.proxy_mode:
            pinner.install()

        if cfg.proxy_mode:
            # no TUN, no guard, nothing to lift: the proxy carries the traffic
            p = Bridge(cfg, log)
            p.ensure()
            was_installed = False
            if not p.alive():
                log("bridge is not running — a rotation would be invisible to "
                    "opencode; starting it", "WARN")
        else:
            was_installed = fw.installed()
            if was_installed:
                fw.lift()
            state.update(degraded=bool(was_installed))

        spent = _spent_blocks(cfg, state)

        # ---- phase 1: rotate keys (fast) ---------------------------------
        if cfg.rotation_mode in ("auto", "keys"):
            for i in range(1, cfg.keys_attempts + 1):
                if time.monotonic() - t0 > cfg.rotation_timeout:
                    log("rotation budget exhausted during key rotation", "WARN")
                    break
                ok, out = warp.rotate_keys()
                if not ok:
                    log(f"rotate-keys failed: {out[:120]!r} — falling back", "WARN")
                    break
                cand = _wait_for_egress(cfg, warp, old64, t0)
                if try_candidate(f"rotate-keys#{i}", cand, old64, spent):
                    break

        # ---- phase 2: full re-registration (slower, different pool) ------
        if not result["ok"] and cfg.rotation_mode == "register":
            log("using the registration path (OUC_ROTATION_MODE=register)")
        if not result["ok"] and cfg.rotation_mode in ("auto", "register"):
            for cycle in range(1, cfg.reg_retries + 1):
                if time.monotonic() - t0 > cfg.rotation_timeout:
                    log("rotation budget exhausted during re-registration", "WARN")
                    break
                warp.disconnect()
                warp.registration_delete()
                log(f"waiting {cfg.settle}s for the old registration to clear")
                _recovery_sleep(cfg, cfg.settle)
                reg_ok = False
                for attempt in range(1, cfg.reg_retries + 1):
                    ok, out = warp.registration_new()
                    if ok:
                        reg_ok = True
                        log(f"registration new: ok (attempt {attempt}, cycle {cycle})")
                        break
                    if attempt < cfg.reg_retries:
                        delay = cfg.reg_backoff * (2 ** (attempt - 1))
                        log(f"registration new failed: {out[:120]!r} — retry in {delay}s", "WARN")
                        _recovery_sleep(cfg, delay)
                if not reg_ok:
                    log("could not register a new device", "ERROR")
                    continue
                warp.mode_warp()
                warp.connect()
                cand = _wait_for_egress(cfg, warp, old64, t0)
                if try_candidate(f"re-register#{cycle}", cand, old64, spent):
                    break

        if not result["ok"]:
            tried = ", ".join(f"{a['how']}={a['block'] or '-'} ({a.get('reason','')})"
                              for a in result["attempts"]) or "nothing"
            result["error"] = ("no fresh /64 available right now; every candidate was "
                               f"spent or unverifiable [{tried}]")
            raise RotationError(result["error"])

        # 5. success: record it (with timestamps) and close the gate again
        result.pop("_fallback", None)
        st = state.load()
        # One list holds WARP /64s and Psiphon /32s: `blacklist_state` prunes,
        # de-duplicates and timestamps both shapes, so a Psiphon address is not
        # dropped the moment WARP rotates again.
        blacklist, ts_map = blacklist_state(
            cfg, state, old64 if getattr(cfg, 'rotation_quota_evidence', True) else "")
        # An unresolved transport error is not evidence of exhausted quota.
        result['quota_evidence'] = getattr(cfg, 'rotation_quota_evidence', True)
        blacklist = blacklist[-200:]
        result["duration"] = round(time.monotonic() - t0, 2)
        state.update(blacklist=blacklist, blacklist_ts=ts_map,
                     last_block_reused=False,
                     current=result["new"], hops=int(st.get("hops", 0)) + 1,
                     last_hop=now(), pending_wall=False, pending_since=0,
                     last_error="", degraded=False,
                     active_socks_host="127.0.0.1",
                     route_generation=_next_route_generation(st),
                     last_rotation=result)
        if cfg.kill_switch and not cfg.proxy_mode:
            if fw.install(GUARD_TUNNEL):
                log("kill-switch re-installed")
            else:
                log("kill-switch could not be re-installed (tunnel is up)", "WARN")
        log(f"rotation done in {result['duration']}s via {result['how']}: "
            f"{old64 or '?'} -> {norm64(result['new'])}"
            + ("" if not result["verified"] else " (verified with a real request)"))
        return result

    except RotationError as exc:
        result["error"] = str(exc)
    except Exception as exc:  # never let a rotation crash the supervisor
        result["error"] = f"unexpected: {exc}"
        try:
            log(f"rotation raised {type(exc).__name__}: {exc}\n"
                + traceback.format_exc(), "ERROR")
        except Exception:
            pass
    finally:
        el = time.monotonic() - t0
        result["duration"] = round(el, 2)
        if not result["ok"]:
            log(f"rotation FAILED after {result['duration']}s: {result['error']}", "ERROR")
            tunnel_up = Warp(cfg, log).connected()
            if cfg.kill_switch and not cfg.proxy_mode:
                if tunnel_up:
                    if was_installed and fw.install(GUARD_TUNNEL):
                        log("tunnel is up — kill-switch restored")
                    state.update(degraded=False, last_error=result["error"],
                                 last_rotation=result)
                else:
                    if fw.installed():
                        fw.lift()
                    result["degraded"] = True
                    state.update(degraded=True, last_error=result["error"],
                                 pending_wall=True, pending_since=now(),
                                 last_rotation=result)
                    log("kill-switch LIFTED: no tunnel, so the machine keeps its "
                        "internet. The real IP IS VISIBLE until the tunnel returns.",
                        "SECURITY")
            else:
                state.update(last_error=result["error"], last_rotation=result)
        try:
            lock.__exit__(None, None, None)
        except Exception:
            pass
    return result


def rotate(cfg: Config, log: Log, state: State, why: str = "",
           backend: str = "") -> dict:
    """Take the rotation lease before route, firewall, pin or state changes."""
    lock = StateLock(cfg.rotation_lock, blocking=False, fix_mode=False)
    try:
        lock.__enter__()
    except (BlockingIOError, StateLockError) as exc:
        return {"ok": False, "error": ("rotation already in progress"
                if isinstance(exc, BlockingIOError) else str(exc)),
                "why": why, "attempts": []}
    try:
        return _rotate_locked(cfg, log, state, why, backend)
    finally:
        lock.__exit__(*sys.exc_info())


def _rotate_locked(cfg: Config, log: Log, state: State, why: str = "",
                   backend: str = "") -> dict:
    """Rotate on the escalation ladder: WARP first, Psiphon when WARP is spent.

    Every caller (hop, run, resume, agent, repair, the supervisor) goes through
    here, so the policy lives in one place:

      1. WARP is tried first while the ladder says WARP.
      2. Each *failed candidate* counts toward OUC_WARP_FALLBACK_THRESHOLD. When
         the streak reaches it — or WARP is simply unavailable — the next
         attempt escalates to Psiphon with no human in the loop.
      3. Psiphon stays active until its blacklist window elapses (the burned
         WARP /64s replenish after `blacklist_ttl`) or every region has been
         cycled, at which point WARP is probed again.

    `backend` forces one side of the ladder for a single call.
    """
    forced = (backend or "").lower()
    if forced not in ("", *BACKENDS):
        log(f"ignoring unknown backend {backend!r}", "WARN")
        forced = ""
    st = state.load()
    target = choose_backend(cfg, state, forced, log)
    pinner = Pinner(cfg, log, state)

    if target == BACKEND_RISEUP:
        # Riseup, like Psiphon, needs WARP's TUN out of the way: otherwise the
        # OpenVPN control connection and the relay's own dial-outs leave via
        # WARP and the measured exit is WARP's, not the gateway's.
        _clear_warp_tun_for_psiphon(cfg, state, log)
        result = _rotate_riseup(cfg, log, state, why or "rotation")
        if result.get("ok"):
            return result
        _restore_warp_tun(cfg, state, log,
                          why="the Riseup attempt did not take")
        if forced == BACKEND_RISEUP or cfg.backend_mode == BACKEND_RISEUP:
            return result
        # A failed third rung is not the end of the ladder: try Psiphon, then
        # WARP, while the operator has not pinned Riseup.
        psiphon = Psiphon(cfg, log)
        ps_ok, _ps_why = psiphon.available()
        if ps_ok:
            log("backend: Riseup could not produce a working exit - trying "
                "Psiphon", "WARN")
            recovered = _rotate_psiphon(cfg, log, state, why or "rotation")
            if recovered.get("ok"):
                return recovered
            _restore_warp_tun(cfg, state, log,
                              why="the Psiphon recovery did not take")
        if cfg.backend_mode != BACKEND_PSIPHON:
            log("backend: trying WARP after the failed fallbacks", "WARN")
            st = state.load()
            state.update(active_backend=BACKEND_WARP,
                         active_socks_host="127.0.0.1",
                         active_socks_port=_bridge_socks_for(cfg, BACKEND_WARP),
                         route_generation=_next_route_generation(st))
            alt = _rotate_warp(cfg, log, state, why or "rotation")
            if alt.get("ok"):
                _activate_backend(cfg, state, log, BACKEND_WARP, pinner)
                return alt
        return result

    if target == BACKEND_PSIPHON:
        _clear_warp_tun_for_psiphon(cfg, state, log)
        result = _rotate_psiphon(cfg, log, state, why or "rotation")
        if result.get("ok"):
            return result
        # Psiphon could not carry traffic: WARP is going to, so put its TUN
        # back before we hand the host back to it.
        _restore_warp_tun(cfg, state, log, why="the fallback attempt did not take")
        # A failed fallback is not the end of the ladder: try Riseup, then WARP
        # once more, unless the operator pinned Psiphon.
        if forced != BACKEND_PSIPHON and cfg.backend_mode != BACKEND_PSIPHON:
            riseup = Riseup(cfg, log)
            r_ok, _r_why = riseup.available()
            if r_ok:
                log("backend: trying Riseup after the failed Psiphon rotation",
                    "WARN")
                _clear_warp_tun_for_psiphon(cfg, state, log)
                recovered = _rotate_riseup(cfg, log, state, why or "rotation")
                if recovered.get("ok"):
                    return recovered
                _restore_warp_tun(cfg, state, log,
                                  why="the Riseup recovery did not take")
            st = state.load()
            state.update(active_backend=BACKEND_WARP,
                         active_socks_host="127.0.0.1",
                         active_socks_port=_bridge_socks_for(cfg, BACKEND_WARP),
                         route_generation=_next_route_generation(st))
            log("backend: Psiphon could not produce a working exit — trying WARP",
                "WARN")
            state.update(active_backend=BACKEND_WARP,
                         active_socks_port=_bridge_socks_for(cfg, BACKEND_WARP))
            alt = _rotate_warp(cfg, log, state, why or "rotation")
            if alt.get("ok"):
                _activate_backend(cfg, state, log, BACKEND_WARP, pinner)
                return alt
        return result

    # A completed cycle may request a WARP probe once. Reset progress only
    # under the outer rotation lease so a failed probe can start a new pass.
    regions = set(cfg.psiphon_regions or [])
    visited = st.get("psiphon_cycle_visited")
    visited = set(visited) if isinstance(visited, list) else set()
    if (not forced and cfg.backend_mode == "auto" and
            st.get("active_backend") == BACKEND_PSIPHON and regions and
            regions.issubset(visited)):
        state.update(psiphon_cycle_visited=[],
                     psiphon_cycle_count=int(st.get("psiphon_cycle_count") or 0) + 1)

    # ---- WARP phase -----------------------------------------------------
    # If a fallback episode left WARP's TUN down, put it back *before* probing.
    # Measured live: `ouc hop --backend warp` from a Psiphon episode rotated
    # nothing and failed with "no fresh /64 available" because the probe was
    # reading the bare host route — there was no tunnel to measure.
    _restore_warp_tun(cfg, state, log)
    # Point the bridge at WARP before probing: after a fallback episode the
    # dynamic bridge would otherwise still measure Psiphon's egress and call it
    # a WARP result. Remember the previous route so a failed return can put it
    # back instead of leaving state claiming a tunnel that did not take.
    prior = state.load()
    prior_backend = prior.get("active_backend") or BACKEND_WARP
    state.update(active_backend=BACKEND_WARP,
                 active_socks_host="127.0.0.1",
                 active_socks_port=_bridge_socks_for(cfg, BACKEND_WARP),
                 route_generation=_next_route_generation(prior))
    if cfg.proxy_mode:
        Bridge(cfg, log).ensure(needed=True)
    result = _rotate_warp(cfg, log, state, why or "rotation")
    if result.get("ok"):
        _activate_backend(cfg, state, log, BACKEND_WARP, pinner)
        # Only after WARP has passed rotation/verification and actually become
        # the active route: until then the existing fallback is the recovery
        # path. Use the route we came from, not the state _activate_backend
        # just wrote — reading it back made this branch unreachable.
        fresh = state.load()
        if fresh.get("active_backend") == BACKEND_WARP:
            if prior_backend == BACKEND_PSIPHON:
                Psiphon(cfg, log).stop()
            elif prior_backend == BACKEND_RISEUP:
                try:
                    Riseup(cfg, log).stop()
                except Exception:
                    pass
        return result

    # A failed automatic return is not an ordinary WARP-first failure: the
    # machine was already relying on a fallback, and the bridge was pointed at
    # WARP for the probe. Rotate within that fallback immediately instead of
    # waiting to accumulate a new fallback threshold.
    auto_return = not forced and cfg.backend_mode == "auto"
    returning = prior_backend in (BACKEND_PSIPHON, BACKEND_RISEUP)
    if returning and auto_return and result.get("error") != "rotation already in progress":
        if prior_backend == BACKEND_RISEUP:
            log("backend: WARP return failed; attempting Riseup recovery", "WARN")
            _clear_warp_tun_for_psiphon(cfg, state, log)
            recovered = _rotate_riseup(cfg, log, state,
                                       why or "failed WARP return")
            if recovered.get("ok"):
                state.update(fallback_activated_at=now())
                recovered["returned_after_failed_warp"] = True
                recovered["failed_warp_return"] = result
                return recovered
            log("backend: Riseup recovery after failed WARP return also failed",
                "ERROR")
            _restore_warp_tun(cfg, state, log,
                              why="both return and recovery failed")
            result["riseup_recovery"] = recovered
            return result
        log("backend: WARP return failed; attempting Psiphon recovery", "WARN")
        _clear_warp_tun_for_psiphon(cfg, state, log)
        recovered = _rotate_psiphon(cfg, log, state, why or "failed WARP return")
        if recovered.get("ok"):
            state.update(fallback_activated_at=now())
            recovered["returned_after_failed_warp"] = True
            recovered["failed_warp_return"] = result
            return recovered
        log("backend: Psiphon recovery after failed WARP return also failed", "ERROR")
        _restore_warp_tun(cfg, state, log, why="both return and recovery failed")
        result["psiphon_recovery"] = recovered
        return result
    if returning:
        # No automatic recovery is allowed (forced WARP or an operator pin):
        # put a still-healthy fallback route back instead of leaving state on a
        # WARP probe that did not take.
        restored_fallback = ""
        if prior_backend == BACKEND_PSIPHON:
            try:
                ps = Psiphon(cfg, log)
                if ps.pid() and ps.socks_open():
                    restored_fallback = BACKEND_PSIPHON
            except Exception:
                restored_fallback = ""
        elif prior_backend == BACKEND_RISEUP:
            try:
                if Riseup(cfg, log).connected():
                    restored_fallback = BACKEND_RISEUP
            except Exception:
                restored_fallback = ""
        if restored_fallback:
            log(f"backend: WARP return failed; the {restored_fallback} fallback "
                "is still healthy - restoring its route", "WARN")
            st2 = state.load()
            state.update(
                active_backend=restored_fallback,
                active_socks_host=_bridge_socks_host_for(cfg, restored_fallback),
                active_socks_port=_bridge_socks_for(cfg, restored_fallback),
                route_generation=_next_route_generation(st2))
            Bridge(cfg, log).ensure(needed=True)
            result["restored_backend"] = restored_fallback
        return result
    if forced == BACKEND_WARP or cfg.backend_mode == BACKEND_WARP:
        return result

    # ---- escalation -----------------------------------------------------
    tried = len(result.get("attempts") or []) or 1
    st = state.load()
    streak = int(st.get("warp_fail_streak") or 0) + tried
    state.update(warp_fail_streak=streak)
    psiphon = Psiphon(cfg, log)
    ps_ok, ps_why = psiphon.available()
    riseup = Riseup(cfg, log)
    r_ok, r_why = riseup.available()
    warp_usable = bool(cfg.warp_bin)
    reason = ""
    if not warp_usable:
        reason = "warp-cli is not installed"
    elif cfg.backend_mode == BACKEND_PSIPHON:
        reason = f"OUC_BACKEND_MODE={BACKEND_PSIPHON}"
    elif cfg.backend_mode == BACKEND_RISEUP:
        reason = f"OUC_BACKEND_MODE={BACKEND_RISEUP}"
    elif streak >= cfg.warp_fallback_threshold:
        reason = (f"{streak} failed WARP attempts "
                  f"(threshold {cfg.warp_fallback_threshold})")
    if not reason or not (ps_ok or r_ok):
        return result
    # A completed Psiphon cycle means the next rung, not another pass over the
    # same regions. Only `auto` climbs; an explicit Psiphon pin stays on it.
    ps_regions = set(cfg.psiphon_regions or [])
    ps_visited = st.get("psiphon_cycle_visited")
    ps_visited = set(ps_visited) if isinstance(ps_visited, list) else set()
    ps_done = (cfg.backend_mode == "auto" and bool(ps_regions)
               and ps_regions.issubset(ps_visited))
    if ps_ok and not ps_done and cfg.backend_mode != BACKEND_RISEUP:
        log(f"backend: escalating to Psiphon - {reason}", "WARN")
        # Do not record a fallback episode here: if Psiphon cannot produce a
        # working exit there is no episode to time out, and a stray timestamp
        # would make `status` claim a fallback that never happened. The rotation
        # sets it itself on success.
        _clear_warp_tun_for_psiphon(cfg, state, log)
        escalated = _rotate_psiphon(cfg, log, state, why or "rotation")
        if escalated.get("ok"):
            escalated["escalated_from"] = BACKEND_WARP
            escalated["escalation_reason"] = reason
            return escalated
        # Leaving WARP's TUN down after a failed escalation would be a silent
        # outage dressed up as a failed rotation.
        _restore_warp_tun(cfg, state, log,
                          why="the fallback attempt did not take")
        log("backend: Psiphon did not produce a working exit either", "ERROR")
    elif ps_done:
        log("backend: every Psiphon region has been cycled - escalating to "
            "Riseup", "WARN")
    if r_ok and cfg.backend_mode != BACKEND_PSIPHON:
        log(f"backend: escalating to Riseup - {reason}", "WARN")
        _clear_warp_tun_for_psiphon(cfg, state, log)
        escalated = _rotate_riseup(cfg, log, state, why or "rotation")
        if escalated.get("ok"):
            escalated["escalated_from"] = BACKEND_WARP
            escalated["escalation_reason"] = reason
            return escalated
        _restore_warp_tun(cfg, state, log,
                          why="the Riseup attempt did not take")
        log("backend: Riseup did not produce a working exit either", "ERROR")
    return result


def scan_wall(cfg: Config, state: State, log: Log, baseline: bool = False) -> dict:
    """One idempotent detection pass over opencode's log.

    Idempotency: we always advance the stored byte offset to the end of what we
    read, and remember the log's identity (dev/inode). Re-running the scan over
    the same bytes therefore cannot trigger twice, and a rotated/truncated log
    resets the offset instead of mis-reading.
    """
    path = cfg.opencode_log
    out = {"checked": False, "wall": False, "action": "none", "detail": ""}
    try:
        st = os.stat(path)
    except OSError:
        return out
    out["checked"] = True

    with StateLock(cfg.state_lock):
        s = state.load()
        log_id = f"{st.st_dev}:{st.st_ino}"
        offset = int(s.get("offset") or 0)
        if baseline and s.get("log_id") != log_id:
            # first pass after a (re)start: everything already in the log was
            # written before we existed, so it must not trigger a rotation.
            try:
                with open(path, "rb") as fh:
                    fh.seek(max(0, st.st_size - 64))
                    tail = fh.read(st.st_size - max(0, st.st_size - 64))
                sig = hashlib.sha256(tail).hexdigest()
            except OSError:
                sig = ""
            state.save({**s, "log_id": log_id, "offset": st.st_size,
                        "tail_sig": sig, "wall_partial": ""})
            out["detail"] = f"baselined at {st.st_size} bytes (history ignored)"
            return out
        if s.get("log_id") != log_id or st.st_size < offset:
            offset = 0                     # new or rotated log
        elif offset and s.get("tail_sig"):
            # same file, plausible size: verify the bytes before the offset are
            # still the ones we consumed. Catches truncate+rewrite to the same
            # length, which a size check alone cannot see.
            try:
                with open(path, "rb") as fh:
                    fh.seek(max(0, offset - 64))
                    tail = fh.read(offset - max(0, offset - 64))
                if hashlib.sha256(tail).hexdigest() != s["tail_sig"]:
                    offset = 0
            except OSError:
                offset = 0
        if st.st_size == offset:
            state.save({**s, "log_id": log_id, "offset": offset})
            out["detail"] = "no new bytes"
            return out

        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read(min(MAX_LOG_READ, st.st_size - offset))
        except OSError as exc:
            out["detail"] = f"read failed: {exc}"
            return out

        new_offset = offset + len(chunk)
        partial = s.get('wall_partial', '') if offset else ''
        records = (partial + chunk.decode('utf-8', 'replace')).splitlines(keepends=True)
        tail = ''
        if records and not records[-1].endswith(('\n', '\r')):
            tail = records.pop()[-MAX_LOG_READ:]
        found = wall_from_chunk(''.join(records).encode())
        hit = found.get('hit', '') if found else ''
        s['wall_partial'] = tail
        try:
            with open(path, "rb") as fh:
                fh.seek(max(0, new_offset - 64))
                tail = fh.read(new_offset - max(0, new_offset - 64))
            sig = hashlib.sha256(tail).hexdigest()
        except OSError:
            sig = ""
        s.update({"log_id": log_id, "offset": new_offset, "tail_sig": sig})
        state.save(s)

        if not hit:
            out["detail"] = f"{len(chunk)} new bytes, no quota signature"
            return out

        out["wall"] = True
        out["detail"] = f"quota signature {hit!r} found"
        state.update(last_wall=now(), pending_wall=True, pending_since=now())
        log(f"quota wall detected ({hit})", "WARN")
        out["action"] = "detected"
        return out


def maybe_rotate_for_wall(cfg: Config, state: State, log: Log) -> dict | None:
    """Rotate if a detected wall is pending and the cooldown has expired."""
    if managed_run_active(cfg):
        return {"ok": False, "skipped": "foreground owns recovery"}
    with StateLock(cfg.state_lock):
        s = state.load()
        if not s.get("pending_wall"):
            return None
        age = now() - int(s.get("last_hop") or 0)
        if age < cfg.cooldown:
            log(f"wall pending, waiting out cooldown ({age}s < {cfg.cooldown}s)")
            return {"ok": False, "skipped": "cooldown", "wait": cfg.cooldown - age}
    return rotate(cfg, log, state, why="quota-wall")


# --------------------------------------------------------------------------
# supervisor
# --------------------------------------------------------------------------

class Supervisor:
    def __init__(self, cfg: Config, log: Log):
        self.cfg = cfg
        self.log = log
        self.state = State(cfg)
        self.fw = Firewall(cfg, log, self.state)
        self.pinner = Pinner(cfg, log, self.state)
        self.bridge = Bridge(cfg, log)
        self.warp = Warp(cfg, log)
        self.stop = False
        saved = self.state.load()
        self.last_request = str(saved.get("last_hop_request") or "")
        # Both the normal and fallback request files survive a restart. One
        # last ID alone lets them replay each other forever on alternating ticks.
        self.handled_requests = [str(x) for x in saved.get("handled_hop_requests", []) if x]
        if self.last_request and self.last_request not in self.handled_requests:
            self.handled_requests.append(self.last_request)
        self.last_repair = float("-inf")
        self._was_connected = None      # for reconnect-edge detection
        self._addr_checked = float("-inf")  # monotonic last live-egress check

    ADDRESS_CHECK_SECS = 60

    def sync_address(self) -> None:
        """Refresh state['current'] when WARP is using a different address.

        Cheap on purpose: it probes the live egress only when the tunnel has
        just come back (a restart, a reconnect) or every ADDRESS_CHECK_SECS.
        """
        try:
            conn = self.warp.connected()
        except Exception:
            return
        edge = bool(conn) and self._was_connected is False
        self._was_connected = conn
        if not conn:
            return
        due = (time.monotonic() - self._addr_checked) >= self.ADDRESS_CHECK_SECS
        if not (edge or due):
            return
        self._addr_checked = time.monotonic()
        try:
            sync_current(self.cfg, self.state, self.log,
                         why="warp reconnected" if edge else "periodic check")
        except Exception as exc:
            self.log(f"address sync skipped: {exc}", "WARN")

    def heartbeat(self, note: str = "") -> None:
        try:
            atomic_write_json(self.cfg.heartbeat,
                              {"pid": os.getpid(), "ts": now(), "note": note})
        except OSError:
            pass

    def ensure_pin(self, tunnel_up: bool) -> None:
        """Keep opencode on the IPv6 path — but never break it when there is none.

        Pinning is only useful while the tunnel carries IPv6; if the tunnel is
        down the pin is removed so opencode keeps working over IPv4.
        """
        if not self.cfg.pin or self.cfg.proxy_mode:
            # proxy mode: every opencode request already leaves through WARP,
            # and there is no local IPv6 route to pin to
            return
        if not tunnel_up:
            if self.pinner.current_block():
                self.pinner.remove()
            return
        st = self.state.load()
        stale = now() - int(st.get("pin_ts") or 0) > self.cfg.pin_refresh
        if not self.pinner.current_block() or stale:
            self.pinner.install()

    def ensure_tunnel(self) -> None:
        """Keep the tunnel up — and never deadlock trying."""
        if self.warp.connected():
            if self.state.load().get("degraded") and self.cfg.kill_switch:
                if self.fw.install():
                    self.state.update(degraded=False)
                    self.log("tunnel is back — kill-switch restored")
            self.ensure_pin(True)
            return
        self.ensure_pin(False)
        if time.monotonic() - self.last_repair < 15:
            return
        self.last_repair = time.monotonic()
        self.log("tunnel is down — repairing (kill-switch opens during repair)", "WARN")
        if self.fw.installed():
            self.fw.lift()
        self.state.update(degraded=self.cfg.kill_switch)
        for attempt in range(1, 3):
            self.warp.mode_warp()          # proxy mode re-applies proxy+port
            self.warp.connect()
            for _ in range(int(self.cfg.connect_wait / 2)):
                time.sleep(2)
                if self.warp.connected():
                    self.log(f"tunnel repaired ({self.cfg.warp_mode} mode)")
                    if self.cfg.kill_switch and self.fw.install():
                        self.state.update(degraded=False)
                    return
            self.log(f"reconnect attempt {attempt} failed", "WARN")
        # The foreground recovery owner decides whether registration may rotate.
        if managed_run_active(self.cfg):
            self.log("foreground owns recovery; reconnect only, no registration", "WARN")
            return
        # last resort: full rotation (fresh registration)
        res = rotate(self.cfg, self.log, self.state, why="tunnel-down")
        if not res.get("ok"):
            self.log("tunnel repair failed — staying open (real IP visible) and "
                     "retrying next tick", "SECURITY")

    def enforce_firewall(self, backend: str = BACKEND_WARP) -> None:
        """Keep the guard in the dialect the *current backend* can survive.

        Re-arming TUN-only rules while Psiphon is dialling out over the host's
        own interface is a deadlock: the DROP kills every relay connection. The
        reverse mistake — leaving the owner-scoped proxy rules in place after
        returning to WARP — would leave opencode unable to use the tunnel.
        Riseup is a third dialect: the tun interface is allowed, but the
        OpenVPN control channel to its gateway must stay reachable too.
        """
        if self.cfg.proxy_mode:
            return                  # no firewall is managed in proxy mode
        if not self.cfg.kill_switch:
            return
        if backend == BACKEND_PSIPHON:
            wanted = GUARD_PROXY
        elif backend == BACKEND_RISEUP:
            # A userspace Riseup engine dials out over the host's own
            # interface, exactly like Psiphon; a TUN-shaped guard would drop
            # its gateway connection. TUN mode keeps the Riseup dialect.
            wanted = (GUARD_PROXY if self.cfg.riseup_mode == "proxy"
                      else GUARD_RISEUP)
        else:
            wanted = GUARD_TUNNEL
        if backend == BACKEND_WARP and not self.warp.connected():
            if self.fw.installed():
                self.fw.lift()
                self.log("tunnel down — kill-switch lifted", "WARN")
            return
        if backend == BACKEND_RISEUP and not Riseup(self.cfg, self.log).connected():
            if self.fw.installed():
                self.fw.lift()
                self.log("riseup down — kill-switch lifted while repairing", "WARN")
            return
        if self.fw.mode() != wanted or not self.fw.installed():
            if self.fw.install(wanted):
                self.state.update(degraded=False)
                if wanted == GUARD_PROXY and backend == BACKEND_RISEUP:
                    self.log("kill-switch switched to proxy-compatible mode for "
                             "the userspace Riseup backend (egress scoped by "
                             "owner)")
                elif wanted == GUARD_PROXY:
                    self.log("kill-switch switched to proxy-compatible mode for "
                             "the Psiphon fallback (egress scoped by owner)")
                elif wanted == GUARD_RISEUP:
                    self.log("kill-switch switched to Riseup mode (egress scoped "
                             "to the Riseup interface and gateway)")

    def handle_request(self) -> None:
        req, req_path = None, ""
        for path in (self.cfg.hop_request, self.cfg.hop_fallback_request):
            r = read_json(path, None)
            if isinstance(r, dict) and str(r.get("id") or "") not in self.handled_requests:
                req, req_path = r, path
                break
        if not isinstance(req, dict):
            return
        rid = str(req.get("id") or "")
        if not rid or rid in self.handled_requests:
            return
        self.last_request = rid
        self.handled_requests = (self.handled_requests + [rid])[-128:]
        self.log(f"hop request {rid} from {req.get('user', '?')}")
        res = rotate(self.cfg, self.log, self.state, why="manual-hop",
                     backend=str(req.get("backend") or ""))
        payload = {"id": rid, "ok": bool(res.get("ok")), "old": res.get("old", ""),
                   "new": res.get("new", ""), "duration": res.get("duration", 0),
                   "error": res.get("error", ""), "ts": now(),
                   "backend": res.get("backend") or "",
                   "region": res.get("region") or "",
                   "escalated_from": res.get("escalated_from") or "",
                   "escalation_reason": res.get("escalation_reason") or ""}
        result_path = (self.cfg.hop_fallback_result if req_path == self.cfg.hop_fallback_request
                       else self.cfg.hop_result)
        for pth in {result_path, self.cfg.hop_result, self.cfg.hop_fallback_result}:
            try:
                mkdirp(os.path.dirname(pth), 0o755)
                atomic_write_json(pth, payload, mode=0o644)
                os.chmod(pth, 0o644)
            except OSError:
                pass
        self.state.update(last_hop_request=rid, handled_hop_requests=self.handled_requests)

    def backend(self) -> str:
        """Which backend is carrying traffic right now, per state.json."""
        try:
            return str(self.state.load().get("active_backend") or BACKEND_WARP)
        except Exception:
            return BACKEND_WARP

    def on_fallback(self) -> bool:
        return self.backend() in (BACKEND_PSIPHON, BACKEND_RISEUP)

    def ensure_riseup(self) -> None:
        """Own the Riseup tunnel and its relay the way ensure_tunnel() owns WARP.

        A crashed openvpn or relay leaves state saying "riseup" while the SOCKS
        port is dead. Restart the last gateway first (cheap); only a gateway
        that cannot be restored costs a full rotation.
        """
        rs = Riseup(self.cfg, self.log)
        failure = rs.consume_failure()
        if rs.connected():
            return
        if failure:
            # The helper's health gate killed sing-box and exited non-zero.
            # A same-gateway restart would only repeat that failure; move to
            # the next rung (Psiphon when available, otherwise WARP) so the
            # user's traffic does not sit on a dead tunnel.
            psiphon = Psiphon(self.cfg, self.log)
            ps_ok, _ = psiphon.available()
            self.log(f"riseup: supervisor gave up ({failure}) — falling back",
                     "WARN")
            res = rotate(self.cfg, self.log, self.state,
                         why="riseup-helper-failed",
                         backend=BACKEND_PSIPHON if ps_ok else "")
            if not res.get("ok"):
                self.log("riseup: fallback after the helper failure did not "
                         "take — retrying next tick", "WARN")
            return
        if time.monotonic() - getattr(self, "_last_riseup_fix", float("-inf")) < 15:
            return
        self._last_riseup_fix = time.monotonic()
        st = self.state.load()
        guard_is_riseup = (self.fw.mode() == GUARD_RISEUP
                           or (self.cfg.riseup_mode == "proxy"
                               and self.fw.mode() == GUARD_PROXY))
        if self.fw.installed() and guard_is_riseup:
            self.fw.lift()
            self.log("riseup: tunnel down — guard lifted while repairing", "WARN")
        host = str(st.get("riseup_gateway") or "")
        gw = None
        if host:
            try:
                for candidate in rs.gateways(refresh=False):
                    if candidate.get("host") == host:
                        gw = candidate
                        break
            except Exception:
                gw = None
        if gw is not None:
            ok, detail = rs.start(gw)
            if ok:
                relay_ok, relay_detail = rs.ensure_relay()
                if relay_ok:
                    self.state.update(
                        active_socks_host=self.cfg.riseup_socks_host,
                        active_socks_port=self.cfg.riseup_socks_port)
                    self.log(f"riseup: tunnel restored on {host}")
                    return
                self.log(f"riseup: relay could not be restored ({relay_detail})",
                         "ERROR")
                return
            self.log(f"riseup: could not restore {host} ({detail})", "WARN")
        self.log("riseup: no restorable gateway — rotating", "WARN")
        res = rotate(self.cfg, self.log, self.state, why="riseup-down")
        if not res.get("ok"):
            self.log("riseup repair failed — staying open (real IP visible) and "
                     "retrying next tick", "SECURITY")

    def ensure_fallback(self) -> None:
        """Own the Psiphon tunnel the way ensure_tunnel() owns WARP.

        Without this, a `kill -9` on psiphon-tunnel-core leaves the supervisor
        believing the fallback is up: state says psiphon, the port is dead, and
        every request fails until a human notices.
        """
        ps = Psiphon(self.cfg, self.log)
        if ps.pid() and ps.socks_open():
            return
        if time.monotonic() - getattr(self, "_last_fallback_fix", float("-inf")) < 10:
            return
        self._last_fallback_fix = time.monotonic()
        st = self.state.load()
        if ps.pid():
            self.log("fallback: tunnel process is alive but its SOCKS port is "
                     "closed — restarting it", "WARN")
        else:
            self.log("fallback: the Psiphon tunnel is gone — restarting it", "WARN")
        regions = self.cfg.psiphon_regions or ["US"]
        idx = int(st.get("psiphon_region_index") or 0)
        region = regions[idx % len(regions)]
        ps.stop()
        ok, detail = ps.start(region)
        if ok:
            self.state.update(active_socks_port=self.cfg.psiphon_socks_port)
            self.log(f"fallback: tunnel restored on {region}")
        else:
            self.log(f"fallback: could not restore the tunnel ({detail})", "ERROR")

    def tick(self, baseline: bool = False) -> None:
        # The bridge is needed whenever HTTP-proxy traffic must reach SOCKS5:
        # always in proxy mode, and in tunnel mode as soon as the ladder has
        # escalated to a non-WARP backend.
        backend = self.backend()
        on_fallback = backend in (BACKEND_PSIPHON, BACKEND_RISEUP)
        if self.cfg.proxy_mode or on_fallback:
            self.bridge.ensure(needed=True)
        # Scan before the tunnel check: repairing a dead tunnel can block for a
        # minute or more, and a wall that lands during the repair must still be
        # recorded (it is the reason the user is stuck, even if the tunnel is
        # also down). Rotation stays after ensure_tunnel so the two recoveries
        # never race for the same lock.
        if managed_run_active(self.cfg):
            _skip_supervisor_history(self.cfg)
        else:
            scan_wall(self.cfg, self.state, self.log, baseline=baseline)
        if backend == BACKEND_PSIPHON:
            # Psiphon carries the traffic: keep its tunnel alive, keep the IPv6
            # pin off (Psiphon exits are IPv4), and hand the guard over.
            self.ensure_fallback()
            self.ensure_pin(False)
            self.enforce_firewall(backend=BACKEND_PSIPHON)
        elif backend == BACKEND_RISEUP:
            self.ensure_riseup()
            self.ensure_pin(False)
            self.enforce_firewall(backend=BACKEND_RISEUP)
        else:
            self.ensure_tunnel()
            self.sync_address()        # WARP may have moved us on its own
            self.ensure_pin(self.warp.connected())
            self.enforce_firewall(backend=BACKEND_WARP)
        if not managed_run_active(self.cfg):
            maybe_rotate_for_wall(self.cfg, self.state, self.log)
            supervisor_auto_resume(self.cfg, self.state, self.log)
        self.handle_request()
        self.heartbeat()

    def run_forever(self) -> None:
        def _stop(signum, frame):
            self.stop = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        self.log(f"supervisor up (pid {os.getpid()}, mode {self.cfg.mode}, "
                 f"warp {self.cfg.warp_mode}, kill-switch {self.cfg.kill_switch_reason})")
        # startup safety: if the guard is installed but the tunnel is not up,
        # open the gate *before* doing anything else.
        if self.cfg.kill_switch and self.fw.installed() and not self.warp.connected():
            self.fw.lift()
            self.log("startup: guard was installed without a tunnel — lifted it first",
                     "SECURITY")
        if self.cfg.proxy_mode:
            self.warp.mode_warp()      # proxy + SOCKS port, in case it drifted
            self.bridge.ensure()
            self.log(f"proxy mode: opencode must use HTTP_PROXY={self.cfg.http_proxy}")
        self.ensure_pin(self.warp.connected())
        self.heartbeat()
        # Baseline the log *now*, at process start. The first full tick can be
        # delayed by a long tunnel repair; if the baseline were taken then, any
        # wall written in between would be dismissed as pre-existing history.
        try:
            scan_wall(self.cfg, self.state, self.log, baseline=True)
        except Exception as exc:
            self.log(f"startup scan failed: {exc}", "WARN")
        first = True
        while not self.stop:
            try:
                self.tick(baseline=first)
                first = False
            except Exception as exc:
                self.log(f"tick error: {exc}", "ERROR")
            for _ in range(self.cfg.tick * 10):
                if self.stop:
                    break
                time.sleep(0.1)
        self.log("supervisor stopping — removing kill-switch so nothing is stranded")
        try:
            self.fw.teardown()
        except Exception:
            pass
        try:
            self.pinner.remove()
        except Exception:
            pass
        try:
            if self.cfg.proxy_mode:
                self.bridge.stop()
        except Exception:
            pass
        self.heartbeat(note="stopped")


# --------------------------------------------------------------------------
# portable (no systemd) plumbing
# --------------------------------------------------------------------------

def guard_state(cfg: "Config", state, log: "Log") -> tuple[bool, bool]:
    """Return (installed, verified).

    Only root can ask iptables. A normal user must not be told the guard is
    missing just because the kernel refused to answer, so fall back to what the
    supervisor last recorded in state.json.
    """
    data = state.load() if hasattr(state, "load") else (state or {})
    if os.geteuid() == 0:
        return Firewall(cfg, log).installed(), True
    return bool(data.get("guard_installed")), False


def unit_active() -> bool:
    if not systemd_available():
        return False
    rc, out = systemctl("is-active", UNIT_NAME)
    return out.strip() == "active"


def supervisor_alive(cfg: "Config") -> tuple[bool, int, str]:
    """Alive = the systemd unit is active, or a portable daemon answers."""
    if cfg.mode == "systemd" and unit_active():
        try:
            rc, out = systemctl("show", "-p", "MainPID", "--value", UNIT_NAME)
            pid = int(out.strip() or 0)
        except Exception:
            pid = 0
        return True, pid, "systemd unit active"
    alive, pid, why = supervisor_running(cfg)
    return alive, pid, why


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True


def pid_ppid(pid: int) -> int:
    """Parent PID from /proc, or 0 when it cannot be read.

    The userspace helper now supervises sing-box instead of exec'ing it, so the
    SOCKS listener belongs to the helper's child. Port ownership checks must
    accept that child without accepting an unrelated squatter.
    """
    if pid <= 0:
        return 0
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8",
                  errors="replace") as fh:
            for line in fh:
                if line.startswith("PPid:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def _reap_child(pid: int) -> None:
    """Reap a child this process started, if it has already exited.

    `pid_alive()` still sees a zombie, so a stop path that only signals would
    wait its full timeout and leave the entry in the process table. The
    supervisor starts OpenVPN, the relay and the userspace proxy, so it is the
    process that must reap them. A PID owned by another process raises
    ChildProcessError and is ignored.
    """
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def read_pidfile(path: str) -> int:
    try:
        with open(path) as fh:
            return int((fh.read() or "0").split()[0])
    except Exception:
        return 0


def supervisor_running(cfg: Config) -> tuple[bool, int, str]:
    """Return (alive, pid, reason). Alive means PID file valid AND heartbeat fresh."""
    pid = read_pidfile(cfg.pid_file)
    if not pid or not pid_alive(pid):
        return False, pid, "no live process"
    hb = read_json(cfg.heartbeat, {}) or {}
    age = now() - int(hb.get("ts") or 0)
    if age > max(30, cfg.tick * 8):
        return False, pid, f"heartbeat stale ({age}s)"
    return True, pid, "ok"


def daemonize(cfg: Config, argv: list[str]) -> int:
    """Classic double-fork daemon with PID file + flock so we can never double-run."""
    mkdirp(cfg.state_dir)
    if os.fork() > 0:
        # parent waits for the child to publish a heartbeat
        for _ in range(100):
            time.sleep(0.1)
            alive, pid, _ = supervisor_running(cfg)
            if alive:
                print(f"{BRAND} supervisor started (pid {pid})")
                return 0
        print(f"{BRAND} supervisor failed to start — see {cfg.supervisor_log}",
              file=sys.stderr)
        return 1
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    os.chdir("/")
    # hold an exclusive lock for the whole lifetime of the daemon
    try:
        mkdirp(os.path.dirname(cfg.instance_lock) or ".")
        lock_fh = open(cfg.instance_lock, "a+")
    except OSError:
        lock_fh = open(cfg.daemon_lock, "a+")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.stderr.write("another supervisor already holds the lock\n")
        os._exit(1)
    # stdio -> supervisor log
    mkdirp(os.path.dirname(cfg.supervisor_log))
    fd = os.open(cfg.supervisor_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    # stdin gets /dev/null: a readable descriptor. Pointing fd 0 at the log
    # (write-only) is what made every child that reads stdin die with
    # "EBADF: bad file descriptor, read" — opencode does read stdin.
    null_fd = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null_fd, 0)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    for extra in (fd, null_fd):
        if extra > 2:
            os.close(extra)
    with open(cfg.pid_file, "w") as fh:
        fh.write(f"{os.getpid()}\n")
    os.chmod(cfg.pid_file, 0o644)
    log = Log(cfg.supervisor_log, echo=False)
    try:
        Supervisor(cfg, log).run_forever()
    finally:
        try:
            os.unlink(cfg.pid_file)
        except OSError:
            pass
    os._exit(0)


# --------------------------------------------------------------------------
# systemd helpers
# --------------------------------------------------------------------------

def systemd_available() -> bool:
    return bool(shutil.which("systemctl")) and os.path.isdir("/run/systemd/system")


def systemctl(*args, timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(["systemctl", *args], capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except Exception as exc:
        return 1, str(exc)


UNIT_TEMPLATE = """[Unit]
Description=opencode-unlimited supervisor (WARP keepalive, quota rotation, leak guard)
After=network-online.target warp-svc.service
Wants=network-online.target

[Service]
Type=simple
ExecStart={bin} supervise --foreground
Environment=OUC_STATE_DIR={state_dir}
Environment=OUC_TARGET_HOME={home}
Restart=always
RestartSec=10
# never let a crash leave the firewall installed with no tunnel
ExecStopPost=-{bin} killswitch off

[Install]
WantedBy=multi-user.target
"""


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_install(args, cfg: Config, log: Log) -> int:
    root = os.geteuid() == 0
    if not root and not args.assume_root:
        print("install needs root (run via sudo, or use install.sh)", file=sys.stderr)
        return 1
    mkdirp(cfg.state_dir, 0o755)
    for p in (cfg.state_dir, os.path.join(cfg.state_dir, "archive")):
        try:
            os.chmod(p, 0o755)
        except OSError:
            pass

    # config on disk: target home, mode, kill-switch decision
    avail, why = Firewall(cfg, log).available()
    kill_switch = avail and not env_bool("OUC_DISABLE_KILL_SWITCH", False)
    mode = "systemd" if (systemd_available() and not args.portable) else "portable"
    if args.portable:
        mode = "portable"
    atomic_write_json(cfg.config_file, {
        "version": VERSION,
        "mode": mode,
        "target_home": cfg.target_home,
        "kill_switch": kill_switch,
        "kill_switch_note": why,
        "settle": cfg.settle,
        "cooldown": cfg.cooldown,
    })
    print(f"  mode: {mode}" + (" (systemd user session NOT required)" if mode == "systemd" else ""))
    print(f"  kill-switch: {'on' if kill_switch else 'OFF — ' + why}")

    if mode == "systemd":
        mkdirp(UNIT_DIR)
        with open(UNIT_PATH, "w") as fh:
            fh.write(UNIT_TEMPLATE.format(bin=BIN_PATH, state_dir=cfg.state_dir,
                                          home=cfg.target_home))
        systemctl("daemon-reload")
        rc, out = systemctl("enable", "--now", UNIT_NAME)
        if rc != 0:
            print(f"  systemctl enable failed: {out}; falling back to portable",
                  file=sys.stderr)
            mode = "portable"
            merged = read_json(cfg.config_file, {}) or {}
            merged.update({"mode": "portable", "target_home": cfg.target_home,
                           "kill_switch": kill_switch, "version": VERSION})
            atomic_write_json(cfg.config_file, merged)
    if mode == "portable":
        # stop any previous instance first (idempotent install)
        cmd_stop(args, cfg, log, quiet=True)
        mkdirp(cfg.state_dir)
        rc = daemonize(cfg, ["supervise"])
        if rc != 0:
            return rc
    # make sure the tunnel is actually up, not just configured
    warp = Warp(cfg, log)
    if cfg.warp_bin and not warp.connected():
        print("  bringing the WARP tunnel up...")
        warp.mode_warp()
        warp.connect()
        for _ in range(5):
            time.sleep(2)
            if warp.connected():
                break
        if not warp.connected():
            print("  no usable WARP registration — registering a new device")
            for attempt in range(1, 4):
                ok, out = warp.registration_new()
                if ok:
                    break
                time.sleep(3 * attempt)
            warp.mode_warp()
            warp.connect()
            for _ in range(10):
                time.sleep(2)
                if warp.connected():
                    break
    if cfg.warp_bin:
        print(f"  tunnel: {'connected' if warp.connected() else 'NOT connected'}"
              f"  egress: {probe_egress(cfg) or 'none'}")
    pinner = Pinner(cfg, log, State(cfg))
    if cfg.pin and warp.connected():
        if pinner.install():
            print(f"  ipv6 pin: on for {', '.join(cfg.pin_hosts)}")
    print("  installed.")
    return 0


def cmd_start(args, cfg: Config, log: Log) -> int:
    if cfg.mode == "systemd" and systemd_available() and not args.portable:
        rc, out = systemctl("start", UNIT_NAME)
        print(out or "started")
        return rc
    alive, pid, why = supervisor_running(cfg)
    if alive:
        print(f"already running (pid {pid})")
        return 0
    return daemonize(cfg, ["supervise"])


def _controller_pids(cfg: Config, subcmds: tuple) -> list:
    """Our own controller processes for *this* state dir, excluding ourselves.

    `ouc stop` used to stop the supervisor, the bridge and the tunnel, and
    leave anything else running. A foreground `ouc hop` that outlived its
    caller — the ordinary result of a wrapper timing out and killing only
    `sudo`, not the python child — then held the rotation lock for forty
    minutes on a real runner and made the *next* phase fail with "rotation
    already in progress". Stop has to mean stop: nothing of ours keeps running
    and keeps resurrecting a bridge we just removed.
    """
    mine = os.path.realpath(cfg.state_dir)
    skip = {os.getpid(), os.getppid()}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    found = []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid in skip:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = [a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a]
        except OSError:
            continue
        if not any(a in argv for a in subcmds):
            continue
        if not any("ouc" in a for a in argv):
            continue                       # someone else's `hop`/`watchdog`
        try:
            with open(f"/proc/{pid}/environ", "rb") as fh:
                env = fh.read().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        stated = ""
        for item in env:
            if item.startswith("OUC_STATE_DIR="):
                stated = item.split("=", 1)[1]
                break
        if stated and os.path.realpath(stated) != mine:
            continue                       # another sandbox's controller
        found.append(pid)
    return found


def _reap(pids: list, grace: float = 5.0) -> list:
    """SIGTERM, wait, SIGKILL. Returns the pids that refused to die."""
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + grace
    while time.time() < deadline and any(pid_alive(p) for p in pids):
        time.sleep(0.1)
    stuck = [p for p in pids if pid_alive(p)]
    for pid in stuck:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.2)
    return [p for p in stuck if pid_alive(p)]


def _stop_inflight(cfg: Config, log: Log, quiet: bool) -> None:
    """Stop foreground rotations and watchdog runs that belong to this host."""
    pids = _controller_pids(cfg, ("hop", "watchdog", "supervise", "run", "resume"))
    if not pids:
        return
    if not quiet:
        print(f"stopping {len(pids)} in-flight controller process(es): "
              f"{' '.join(map(str, pids))}")
    survived = _reap(pids)
    if survived:
        log(f"stop: pid(s) {survived} ignored SIGKILL — check by hand", "WARN")
    else:
        log(f"stop: reaped in-flight process(es) {pids}")
    # Once a rotation owner is gone its flock is gone too, but the *results*
    # it half-wrote must not be mistaken for a live run.
    try:
        Bridge(cfg, log).stop()          # a dying hop may have re-ensured it
        Psiphon(cfg, log).stop()
        Riseup(cfg, log).stop()
    except Exception:
        pass


def cmd_stop(args, cfg: Config, log: Log, quiet: bool = False) -> int:
    if cfg.mode == "systemd" and systemd_available() and not args.portable:
        rc, out = systemctl("stop", UNIT_NAME)
        if not quiet:
            print(out or "stopped")
        # belt and braces: never leave the guard installed, never leave a pin,
        # and never leave the proxy bridge holding its port
        Firewall(cfg, log).teardown()
        Pinner(cfg, log).remove()
        Bridge(cfg, log).stop()
        Psiphon(cfg, log).stop()
        Riseup(cfg, log).stop()
        return 0
    pid = read_pidfile(cfg.pid_file)
    if not pid or not pid_alive(pid):
        Firewall(cfg, log).teardown()
        Pinner(cfg, log).remove()
        # The supervisor is gone, but the bridge and the fallback tunnel run in
        # their own sessions and can easily have outlived it. Stop them here or
        # nothing ever will.
        Bridge(cfg, log).stop()
        Psiphon(cfg, log).stop()
        Riseup(cfg, log).stop()
        _stop_inflight(cfg, log, quiet)
        if not quiet:
            print("not running")
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    for _ in range(60):
        if not pid_alive(pid):
            break
        time.sleep(0.25)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    Firewall(cfg, log).teardown()
    Bridge(cfg, log).stop()
    Psiphon(cfg, log).stop()
    Riseup(cfg, log).stop()
    _stop_inflight(cfg, log, quiet)
    try:
        os.unlink(cfg.pid_file)
    except OSError:
        pass
    if not quiet:
        print("stopped")
    return 0


def cmd_pin(args, cfg: Config, log: Log) -> int:
    pinner = Pinner(cfg, log, State(cfg))
    action = getattr(args, "action", "status") or "status"
    if action == "on":
        if not pinner.install():
            print("could not pin (no IPv6 address resolved, or pinning disabled)",
                  file=sys.stderr)
            return 1
        print(f"pinned {', '.join(cfg.pin_hosts)} to IPv6 in {cfg.hosts_file}")
        return 0
    if action == "off":
        pinner.remove()
        print("pin removed")
        return 0
    st = pinner.status()
    print(json.dumps(st, indent=2))
    return 0 if (st["installed"] or not st["enabled"]) else 1


def cmd_verify(args, cfg: Config, log: Log) -> int:
    """One real request: is the free tier usable from here right now?"""
    v = verify_request(cfg, log, model=getattr(args, "model", ""))
    print(json.dumps({**v, "model": v.get("model", cfg.test_model), "ipv6_egress": ipv6_egress(cfg)}, indent=2))
    if not v.get("ran"):
        return 2
    return 0 if v.get("ok") else 1


def cmd_status(args, cfg: Config, log: Log) -> int:
    state = State(cfg).load()
    alive, pid, why = supervisor_alive(cfg)
    warp = Warp(cfg, log)
    hb = read_json(cfg.heartbeat, {}) or {}
    ks_installed, ks_verified = guard_state(cfg, state, log)
    pinner = Pinner(cfg, log, State(cfg))
    pin_block = pinner.current_block()
    # `current` must follow reality: a reconnect can change the address with no
    # rotation at all, and `status` is the one place a user looks at both.
    egress_live = probe_egress(cfg)
    try:
        sync_current(cfg, State(cfg), log,
                     egress=egress_live, why="ouc status")
        state = State(cfg).load()
    except Exception:
        pass
    info = {
        "version": VERSION,
        "mode": cfg.mode,
        "supervisor": {"alive": alive, "pid": pid, "reason": why,
                       "heartbeat_age_s": now() - int(hb.get("ts") or 0) if hb else None},
        "warp": {"connected": warp.connected(), "status": warp.status()},
        "egress": egress_live,
        "current_block": norm_block(state.get("current") or "")
                         or norm_block(probe_egress(cfg)),
        "kill_switch": {"configured": cfg.kill_switch, "reason": cfg.kill_switch_reason,
                        "installed": ks_installed, "verified": ks_verified,
                        "degraded": state.get("degraded"),
                        "mode": state.get("guard_mode") or GUARD_OFF,
                        "mode_reason": state.get("guard_reason") or ""},
        "rotation": {"hops": state.get("hops", 0), "last_hop": state.get("last_hop", 0),
                     "blacklisted_blocks": len([b for b in state.get("blacklist", [])
                                                if norm_block(b)]),
                     "last_block_reused": bool(state.get("last_block_reused"))},
        "warp_mode": cfg.warp_mode,
        "proxy": {"enabled": cfg.proxy_mode,
                  "socks": f"127.0.0.1:{cfg.proxy_socks_port}",
                  "http": cfg.http_proxy,
                  "socks_open": port_open("127.0.0.1", cfg.proxy_socks_port),
                  "bridge_open": port_open("127.0.0.1", cfg.proxy_http_port)},
        "pin": {"enabled": cfg.pin, "installed": bool(pin_block),
                "hosts": cfg.pin_hosts, "file": cfg.hosts_file,
                "addresses": [l.split()[0] for l in pin_block.splitlines() if l.strip()]},
        "ipv6_egress": ipv6_egress(cfg),
        "backends": backend_report(cfg, State(cfg)),
        "last_rotation": state.get("last_rotation") or {},
        "pending_wall": state.get("pending_wall", False),
        "last_error": state.get("last_error", ""),
        "path": {"state": cfg.state_file, "log": cfg.opencode_log,
                 "supervisor_log": cfg.supervisor_log},
    }
    if args.json:
        print(json.dumps(info, indent=2))
        return 0
    ok = lambda b: "✓" if b else "✗"
    print(f"\n  {BRAND} {VERSION}  (mode: {cfg.mode})\n")
    print(f"  {ok(alive)} supervisor: {'running (pid %s)' % pid if alive else 'NOT running — ' + why}")
    print(f"  {ok(info['warp']['connected'])} warp tunnel: "
          f"{info['warp']['status'].splitlines()[0] if info['warp']['status'] else 'no warp-cli'}")
    print(f"  {ok(bool(norm_block(info['egress'])))} egress: {info['egress'] or 'unreachable'}"
          f"   block: {info['current_block'] or '?'}")
    bk = info["backends"]
    ps = bk["psiphon"]
    rs = bk["riseup"]
    if bk["mode"] == "warp" and not ps["available"] and not rs["available"]:
        print(f"  · backend: {bk['active']} (fallbacks not installed)")
    else:
        if bk["active"] == BACKEND_PSIPHON:
            where = f"Psiphon ({ps['next_region']} next)"
        elif bk["active"] == BACKEND_RISEUP:
            via = ("userspace proxy" if rs.get("mode") == "proxy"
                   else f"tun {rs['tun_ip'] or '?'}")
            where = (f"Riseup ({rs['gateway'] or 'no gateway'}, {via})")
        else:
            where = "WARP"
        print(f"  · backend: {where}   bridge -> "
              f"socks5://{bk['active_socks_host']}:{bk['active_socks_port']}"
              f"   warp fails {bk['warp']['fail_streak']}/{bk['warp']['fallback_threshold']}")
    ks = info["kill_switch"]
    if not ks["configured"]:
        ks_txt = "off (" + cfg.kill_switch_reason + ")"
    elif ks["installed"]:
        ks_txt = "installed" + ("" if ks["verified"]
                                else " (as recorded by the supervisor — run with sudo to verify)")
    elif ks["verified"]:
        ks_txt = "NOT installed"
    else:
        ks_txt = "unknown (run with sudo to verify)"
    if ks["mode"] == GUARD_PROXY:
        ks_txt += " — proxy mode (egress scoped to the account that runs opencode)"
    elif ks["mode"] == GUARD_RISEUP:
        ks_txt += " — Riseup mode (egress scoped to the Riseup interface)"
    elif ks["mode"] == GUARD_TUNNEL:
        ks_txt += " — tunnel mode (egress scoped to the WARP interface)"
    print(f"  {'!' if ks['degraded'] else ok(ks['installed'])} kill-switch: {ks_txt}"
          + ("   ** DEGRADED: real IP visible while repairing **" if ks["degraded"] else "")
          + (f"   ({ks['mode_reason']})" if ks["mode_reason"] and ks["mode"] == GUARD_OFF
             else ""))
    print(f"  ✓ rotations: {info['rotation']['hops']}   "
          f"blacklisted blocks: {info['rotation']['blacklisted_blocks']}")

    print(f"  ✓ resumes: {int(state.get('resumes') or 0)}   "
          f"walls seen: {int(state.get('walls_seen') or 0)}")
    run = read_json(cfg.run_status_file, None)
    if isinstance(run, dict) and run.get("task_id"):
        h, m = divmod(int(run.get("elapsed_s") or 0) // 60, 60)
        print(f"  » agent run: {run.get('state')} · {h}h{m:02d}m · "
              f"steps {run.get('steps_done')}/{run.get('steps_total')} · "
              f"walls {run.get('walls')} · rotations {run.get('rotations')}"
              + (f" · {run.get('detail')}" if run.get("detail") else ""))
    px = info["proxy"]
    if px["enabled"]:
        print(f"  {'✓' if px['socks_open'] else '!'} warp mode: proxy (no TUN) "
              f"— SOCKS5 {px['socks']}")
        print(f"  {'✓' if px['bridge_open'] else '!'} http bridge: {px['http']} "
              + ("(opencode uses it)" if px["bridge_open"] else "NOT running — run: sudo ouc start"))
    else:
        print(f"  ✓ warp mode: full tunnel (TUN {cfg.tun_iface}), kill-switch armed")

    pin = info["pin"]
    on_fallback = info["backends"]["active"] in (BACKEND_PSIPHON, BACKEND_RISEUP)
    if on_fallback and not pin["installed"]:
        print(f"  ✓ ipv6 pin: off — the {info['backends']['active']} exit is "
              "IPv4, so the pin is lifted for the duration of the fallback")
    elif pin["enabled"]:
        print(f"  {'✓' if pin['installed'] else '!'} ipv6 pin: "
              + (f"on ({', '.join(pin['addresses']) or 'resolved'}) — opencode uses the tunnel"
                 if pin["installed"] else "off — opencode may use IPv4, where rotating /64s does nothing"))
    else:
        print("  ! ipv6 pin: disabled (OUC_PIN=0)")
    if state.get("last_block_reused"):
        print("  ! the last rotation landed on a /64 whose free quota was already "
              "spent — the tunnel works, but you may stay limited until the "
              "window resets")
    if state.get("pending_wall"):
        print("  ! a quota wall was detected and is waiting for the cooldown to expire")
    if state.get("last_error"):
        print(f"  ! last error: {state['last_error']}")
    print()
    return 0 if alive else 1


def cmd_supervise(args, cfg: Config, log: Log) -> int:
    root = os.geteuid() == 0
    if not root:
        print("supervise needs root (it manages the tunnel and the firewall)",
              file=sys.stderr)
        return 1
    if args.foreground or cfg.mode == "systemd":
        Supervisor(cfg, Log(cfg.supervisor_log, echo=True)).run_forever()
        return 0
    return daemonize(cfg, ["supervise"])


def cmd_hop(args, cfg: Config, log: Log) -> int:
    """Manual rotation. As root: do it now. As a user: ask the supervisor."""
    backend = (getattr(args, "backend", "") or "").lower()
    if os.geteuid() == 0:
        res = rotate(cfg, log, State(cfg), why="manual-hop", backend=backend)
        _print_hop(res)
        return 0 if res["ok"] else 1

    # unprivileged path: drop a request file the root supervisor polls
    alive, pid, why = supervisor_alive(cfg)
    if not alive:
        print("supervisor is not running — start it with: sudo ouc start "
              "(or, without root: ouc start --portable)", file=sys.stderr)
        return 1
    rid = uuid.uuid4().hex[:12]
    payload = {"id": rid, "ts": now(), "user": os.environ.get("USER", ""),
               "backend": backend}
    channels = []
    try:
        mkdirp(cfg.user_state_dir)
        atomic_write_json(cfg.hop_request, payload, mode=0o644)
        channels.append((cfg.hop_request, cfg.hop_result))
    except OSError:
        pass
    if not channels:
        try:
            os.makedirs(cfg.hop_fallback_dir, mode=0o1777, exist_ok=True)
            try:
                os.chmod(cfg.hop_fallback_dir, 0o1777)
            except OSError:
                pass
            atomic_write_json(cfg.hop_fallback_request, payload, mode=0o666)
            try:
                os.chmod(cfg.hop_fallback_request, 0o666)
            except OSError:
                pass
            channels.append((cfg.hop_fallback_request, cfg.hop_fallback_result))
        except OSError as exc:
            print(f"cannot hand a hop request to the supervisor: {exc}", file=sys.stderr)
            return 1
    t0 = time.monotonic()
    wait = args.wait if args.wait else 90
    while time.monotonic() - t0 < wait:
        time.sleep(1)
        res = None
        for _, rp in channels:
            r = read_json(rp, None)
            if isinstance(r, dict) and r.get("id") == rid:
                res = r
                break
        if isinstance(res, dict) and res.get("id") == rid:
            _print_hop(res)
            return 0 if res.get("ok") else 1
    print("no answer from the supervisor (timed out)", file=sys.stderr)
    return 1


def _print_hop(res: dict) -> None:
    res = res or {"ok": False, "error": "rotation did not run"}
    backend = res.get("backend") or BACKEND_WARP
    block = norm_block(res.get("old", "")) or "?"
    new_block = norm_block(res.get("new", "")) or "?"
    print(f"  old block: {block}")
    print(f"  new block: {new_block}")
    if backend == BACKEND_PSIPHON:
        region = res.get("region") or "?"
        extra = (f" (escalated from WARP: {res['escalation_reason']})"
                 if res.get("escalated_from") else "")
        print(f"  backend: psiphon, region {region}{extra}")
    elif backend == BACKEND_RISEUP:
        gateway = res.get("gateway") or "?"
        location = res.get("location") or "?"
        extra = (f" (escalated from WARP: {res['escalation_reason']})"
                 if res.get("escalated_from") else "")
        print(f"  backend: riseup, gateway {gateway} ({location}){extra}")
    if res.get("ok"):
        print(f"  ✓ rotated in {res.get('duration', '?')}s — resend your message")
    else:
        print(f"  ✗ rotation failed: {res.get('error', 'unknown')}")
        print("    the machine keeps its internet; try again, or run: ouc repair")


def cmd_repair(args, cfg: Config, log: Log) -> int:
    res = rotate(cfg, log, State(cfg), why="tunnel-down")
    _print_hop(res)
    return 0 if res["ok"] else 1


def cmd_rescue(args, cfg: Config, log: Log) -> int:
    """Get the machine back to a working network, whatever state we're in.

    Order matters: the guard goes first (so nothing is blocked while we work),
    then the fallback tunnel, then the IPv6 pin — a pin left in /etc/hosts
    after a fallback episode is exactly the state that makes opencode
    unreachable — and only then do we try to bring WARP back.
    """
    state = State(cfg)
    print("removing the leak guard...")
    Firewall(cfg, log, state).teardown()
    if Psiphon(cfg, log).stop():
        print("stopped the Psiphon fallback tunnel")
    state.update(active_backend=BACKEND_WARP,
                 active_socks_port=cfg.proxy_socks_port,
                 guard_mode=GUARD_OFF, guard_reason="rescue",
                 pin_lifted_for_backend="", degraded=False,
                 fallback_activated_at=0, warp_fail_streak=0)
    bridge = Bridge(cfg, log)
    if not cfg.proxy_mode:
        try:
            removed = Pinner(cfg, log, state).remove()
        except Exception as exc:
            removed = False
            print(f"  could not remove the pin: {exc}")
        print("ipv6 pin removed from /etc/hosts" if removed
              else "no ipv6 pin was installed")
    if bridge.alive() and not cfg.proxy_mode:
        # tunnel mode does not need a bridge once the fallback is gone
        bridge.stop()
        print("stopped the HTTP bridge")
    warp = Warp(cfg, log)
    if not warp.connected():
        print("reconnecting the tunnel...")
        warp.mode_warp()
        warp.connect()
    print(f"  tunnel: {warp.status().splitlines()[0] if warp.status() else 'unknown'}")
    print(f"  egress: {probe_egress(cfg) or 'unreachable'}")
    print("done. If the egress is empty, the tunnel is still down but the firewall "
          "is gone, so normal internet works.")
    return 0


def cmd_killswitch(args, cfg: Config, log: Log) -> int:
    # With a state handle the guard records which dialect it installed, so an
    # unprivileged `status` / `doctor` can say "kill-switch: tunnel" instead of
    # guessing from the rule list. Without one the install still took effect but
    # left state.json claiming guard_mode=null — which is exactly what a live
    # run reported right after a successful `killswitch on`.
    fw = Firewall(cfg, log, State(cfg))
    if args.action == "on":
        ok = fw.install()
        print("installed" if ok else "could not install (see ouc doctor)")
        return 0 if ok else 1
    if args.action == "off":
        fw.teardown()
        # "off" must mean the host is exactly as it was: no guard, no pin.
        if not cfg.proxy_mode:
            try:
                Pinner(cfg, log, State(cfg)).remove()
            except Exception:
                pass
        print("removed")
        return 0
    print("installed" if fw.installed() else "not installed",
          f"({cfg.kill_switch_reason})")
    return 0


def doctor_proxy(cfg: Config, out: list[str]) -> None:
    """The extra checks that matter when there is no TUN device."""
    out.append("")
    out.append("proxy mode (no TUN):")
    out.append(f"  warp mode            : {cfg.warp_mode}")
    out.append(f"  SOCKS5 127.0.0.1:{cfg.proxy_socks_port:<5} : "
               f"{'open' if port_open('127.0.0.1', cfg.proxy_socks_port) else 'CLOSED'}")
    out.append(f"  HTTP bridge {cfg.http_proxy} : "
               f"{'open' if port_open('127.0.0.1', cfg.proxy_http_port) else 'CLOSED'}")
    W = Warp(cfg, Log(os.path.join(cfg.state_dir, "ouc.log")))
    out.append(f"  warp-cli status      : {(W.status().splitlines() or ['(no answer)'])[0]}")
    egress = probe_egress(cfg)
    out.append(f"  egress via the proxy : {egress or '(none — proxy broken?)'}")
    fam = "IPv6 /64" if ":" in egress else ("IPv4 (portable, not rotatable)" if egress else "unknown")
    out.append(f"  egress family        : {fam}")
    if egress and ":" in egress:
        out.append(f"  current block        : {norm64(egress)}")
    out.append(f"  opencode env         : opencode must run with "
               f"HTTPS_PROXY={cfg.http_proxy}")
    rep = backend_report(cfg)
    ps = rep["psiphon"]
    out.append("")
    out.append("backends (WARP primary, Psiphon fallback):")
    out.append(f"  mode                 : {rep['mode']}   active: {rep['active']}")
    out.append(f"  bridge upstream      : socks5://127.0.0.1:{rep['active_socks_port']} "
               f"(followed live from state.json)")
    out.append(f"  warp fail streak     : {rep['warp']['fail_streak']}"
               f" / escalate at {rep['warp']['fallback_threshold']}")
    state_line = "available" if ps["available"] else f"UNAVAILABLE ({ps['problem']})"
    out.append(f"  psiphon binary       : {state_line}")
    _ps = Psiphon(cfg, log=None)
    _cfg_ok, _cfg_detail = _ps.config_valid()
    out.append(f"  psiphon bootstrap    : "
               f"{'valid' if _cfg_ok else 'INVALID — ' + _cfg_detail}")
    out.append(f"  psiphon tunnel       : "
               f"{('running pid ' + str(ps['pid'])) if ps['running'] else 'not running'}"
               f", socks {ps['socks']} {'open' if ps['socks_open'] else 'CLOSED'}")
    out.append(f"  psiphon next region  : {ps['next_region']} "
               f"(index {ps['region_index']} of {len(ps['regions'])})")
    if not ps["available"]:
        out.append("  fix                  : sudo bash install.sh --with-psiphon")


def backend_report(cfg: Config, state: "State | None" = None) -> dict:
    """Everything the CLI needs to describe the backend ladder."""
    st = (state or State(cfg)).load()
    psiphon = Psiphon(cfg, log=None)
    ok, detail = psiphon.available()
    riseup = Riseup(cfg, log=None)
    r_ok, r_detail = riseup.available()
    active = st.get("active_backend") or BACKEND_WARP
    port = int(st.get("active_socks_port") or 0) or _bridge_socks_for(cfg, active)
    host = str(st.get("active_socks_host") or _bridge_socks_host_for(cfg, active))
    since = int(st.get("fallback_activated_at") or 0)
    return {
        "mode": cfg.backend_mode,
        "active": active,
        "active_socks_port": port,
        "active_socks_host": host,
        "route_generation": _route_generation(st),
        "warp": {"bin": cfg.warp_bin, "socks_port": cfg.proxy_socks_port,
                 "fail_streak": int(st.get("warp_fail_streak") or 0),
                 "fallback_threshold": cfg.warp_fallback_threshold},
        "psiphon": {"available": ok,
                    "problem": "" if ok else detail,
                    "bin": cfg.psiphon_bin,
                    "running": bool(psiphon.pid()),
                    "pid": psiphon.pid(),
                    "socks": psiphon.socks(),
                    "socks_open": psiphon.socks_open(),
                    "rotations": int(st.get("psiphon_rotations") or 0),
                    "region_index": int(st.get("psiphon_region_index") or 0),
                    "next_region": (cfg.psiphon_regions[
                        int(st.get("psiphon_region_index") or 0)
                        % max(1, len(cfg.psiphon_regions))]
                        if cfg.psiphon_regions else ""),
                    "regions": cfg.psiphon_regions,
                    "config": cfg.psiphon_config,
                    "data_dir": cfg.psiphon_data},
        "riseup": {"available": r_ok,
                   "problem": "" if r_ok else r_detail,
                   "mode": cfg.riseup_mode,
                   "bin": (cfg.riseup_proxy_bin
                           if cfg.riseup_mode == "proxy" else cfg.riseup_bin),
                   "proxy_bin": cfg.riseup_proxy_bin,
                   "tls_server_name": riseup.tls_name(
                       st.get("riseup_gateway") or ""),
                   "running": bool(riseup.pid()),
                   "pid": riseup.pid(),
                   "relay_pid": riseup.relay_pid(),
                   "socks": f"{cfg.riseup_socks_host}:{cfg.riseup_socks_port}",
                   "socks_open": port_open(cfg.riseup_socks_host,
                                           cfg.riseup_socks_port),
                   "iface": ("" if cfg.riseup_mode == "proxy"
                             else cfg.riseup_iface),
                   "tun_ip": ("" if cfg.riseup_mode == "proxy"
                              else riseup.tun_ip()),
                   "gateway": st.get("riseup_gateway") or "",
                   "rotations": int(st.get("riseup_rotations") or 0),
                   "gateway_index": int(st.get("riseup_gateway_index") or 0),
                   "config": cfg.riseup_config},
        "fallback_activated_at": since,
        "fallback_age_seconds": (now() - since) if since else 0,
        "warp_probe_at": (since + cfg.blacklist_ttl) if since else 0,
        "pin_lifted_for_backend": st.get("pin_lifted_for_backend") or "",
    }


def cmd_doctor(args, cfg: Config, log: Log) -> int:
    state = State(cfg).load()
    warp = Warp(cfg, log)
    fw = Firewall(cfg, log)
    alive, pid, why = supervisor_alive(cfg)
    problems = []
    ok = lambda c: "✓" if c else "✗"
    print(f"\n  {BRAND} doctor — v{VERSION}\n")
    tun_ok = warp.connected()
    label = "warp tunnel (proxy mode)" if cfg.proxy_mode else "warp tunnel"
    print(f"  {ok(tun_ok)} {label}")
    if not tun_ok:
        if cfg.proxy_mode:
            problems.append(
                f"proxy mode is not usable: warp says "
                f"'{(warp.status().splitlines() or ['?'])[0]}' and nothing is "
                f"listening on 127.0.0.1:{cfg.proxy_socks_port}")
        else:
            problems.append("tunnel down: run 'sudo ouc repair'")
    print(f"  {ok(alive)} supervisor ({cfg.mode})")
    if not alive:
        problems.append("supervisor not running: 'sudo ouc start'")
    egress = probe_egress(cfg)
    print(f"  {ok(bool(norm64(egress)))} IPv6 egress: {egress or 'none'}")
    if not norm64(egress):
        problems.append("no IPv6 egress")
    avail, why2 = fw.available()
    ks_inst, ks_ver = guard_state(cfg, State(cfg), log)
    ks_mark = ok(ks_inst) if cfg.kill_switch else "–"   # "off on purpose" is not a failure
    print(f"  {ks_mark} kill-switch"
          + ("" if cfg.kill_switch else f" (off: {cfg.kill_switch_reason})")
          + ("" if ks_ver else " (as recorded; sudo verifies)"))
    if cfg.kill_switch and avail and ks_ver and not ks_inst:
        problems.append("kill-switch configured but not installed")
    print(f"  {'!' if state.get('degraded') else '✓'} leak posture: "
          + ("DEGRADED — real IP visible while the tunnel is being repaired"
             if state.get("degraded") else "tunnel-only"))
    print(f"  {ok(os.path.exists(cfg.opencode_log))} opencode log readable: {cfg.opencode_log}")
    print(f"  {ok(bool(cfg.oc_bin and os.access(cfg.oc_bin, os.X_OK)))} opencode binary: {cfg.oc_bin}")
    print(f"  ✓ rotations: {state.get('hops', 0)}  "
          f"blocks blacklisted: {len([b for b in state.get('blacklist', []) if norm64(b)])}")

    print(f"  {ok(bool(cfg.oc_bin and os.access(cfg.oc_bin, os.X_OK)))} "
          f"auto-resume: {'on (supervisor may continue the session)' if cfg.auto_resume else 'off (ouc run always resumes)'}"
          f"   max {cfg.resume_max} attempt(s), budget {cfg.resume_budget}s")
    bad = [b for b in state.get("blacklist", []) if not norm64(b)]
    print(f"  {ok(not bad)} blacklist hygiene (no empty/invalid blocks)")
    # psiphon fallback engine: installed, executable, bootstrap config valid.
    # This runs in both tunnel and proxy mode — the fallback must be ready
    # before it is needed, not discovered missing mid-escalation.
    ps = Psiphon(cfg, log)
    ps_ok, ps_detail = ps.available()
    ps_cfg_ok, ps_cfg_detail = ps.config_valid()
    print(f"  {ok(ps_ok and ps_cfg_ok)} psiphon fallback: "
          + (f"ready ({ps_detail})" if ps_ok else f"UNAVAILABLE ({ps_detail})")
          + ("" if ps_cfg_ok else f" — bootstrap config {ps_cfg_detail}"))
    if not ps_ok:
        problems.append(
            "psiphon-tunnel-core not installed: run "
            "'sudo bash install.sh --with-psiphon' (or set OUC_PSIPHON_BIN)")
    elif not ps_cfg_ok:
        problems.append(
            f"psiphon bootstrap config invalid ({ps_cfg_detail}): "
            "delete it and run 'ouc hop --backend psiphon' to regenerate")
    # Riseup is the optional third rung. It is not a problem when openvpn is
    # simply absent, but it is when the operator pinned it or it is carrying
    # traffic and cannot.
    rs = Riseup(cfg, log)
    rs_ok, rs_detail = rs.available()
    rs_live = rs.connected()
    rs_active = (state.get("active_backend") == BACKEND_RISEUP)
    rs_proxy = cfg.riseup_mode == "proxy"
    rs_endpoint = (f"{cfg.riseup_socks_host}:{cfg.riseup_socks_port}"
                   if rs_proxy
                   else f"{cfg.riseup_iface} ({rs.tun_ip() or 'no ip'})")
    print(f"  {ok(rs_ok and (rs_live or not rs_active))} riseup fallback "
          f"({'proxy' if rs_proxy else 'tun'}): "
          + (f"ready ({rs_detail})" if rs_ok else f"unavailable ({rs_detail})")
          + (f" · {'proxy' if rs_proxy else 'tunnel'} "
             f"{'up' if rs_live else 'DOWN'} on {rs_endpoint}"
             if rs_active else ""))
    if cfg.backend_mode == BACKEND_RISEUP and not rs_ok:
        problems.append(
            "OUC_BACKEND_MODE=riseup but its engine is unavailable: build the "
            "bundled proxy with helpers/riseup-proxy/build.sh, install openvpn "
            "for tun mode, or set OUC_RISEUP_PROXY_BIN")
    elif rs_active and not rs_live:
        problems.append(
            "the active backend is Riseup but its engine is down: run "
            "'ouc hop --backend riseup'")
    # advertising check: this build must never plant agent rules
    planted = os.path.join(cfg.target_home, ".opencode/AGENTS.md")
    if os.path.exists(planted):
        print(f"  ! {planted} exists — it is not ours; this build never writes agent rules")
    else:
        print("  ✓ no agent-rule/credits file planted by this tool")
    if cfg.proxy_mode:
        print()
        print("  proxy mode (no TUN):")
        print(f"    warp mode            : {cfg.warp_mode}")
        print(f"    SOCKS5 127.0.0.1:{cfg.proxy_socks_port:<5} : "
              f"{'open' if port_open('127.0.0.1', cfg.proxy_socks_port) else 'CLOSED'}")
        print(f"    HTTP bridge {cfg.http_proxy} : "
              f"{'open' if port_open('127.0.0.1', cfg.proxy_http_port) else 'CLOSED'}")
        egress = probe_egress(cfg)
        fam = ("IPv6 /64 (rotatable)" if egress and ":" in egress
               else ("IPv4 — the proxy is bypassed" if egress else "unknown"))
        print(f"    egress via the proxy : {egress or '(none — proxy broken?)'}")
        print(f"    egress family        : {fam}")
        if egress and ":" in egress:
            print(f"    current block        : {norm64(egress)}")
        print(f"    opencode must run with HTTPS_PROXY={cfg.http_proxy}")
        print("    or simply            : ouc lane <your opencode args>")
        if not port_open("127.0.0.1", cfg.proxy_http_port):
            problems.append("HTTP bridge is down: run 'sudo ouc start' or 'ouc hop'")
        if egress and ":" not in egress:
            problems.append("the proxy is not being used: check HTTPS_PROXY "
                            "in the environment opencode runs in")
    print()
    for p in problems:
        print(f"  ! {p}")
    return 0 if not problems else 1


def cmd_lane(args, cfg: Config, log: Log) -> int:
    """Launch the real opencode with opencode.ai pinned to an IPv6 edge.

    Guarantees:
      * stdout is the program's own stdout — we exec, we never pipe.
      * nothing is appended, prefixed or signed.
    """
    real = cfg.oc_bin
    if not real or not os.access(real, os.X_OK):
        print(f"opencode binary not found ({real}); set OUC_OC_BIN", file=sys.stderr)
        return 127

    if cfg.proxy_mode:
        # proxy mode: the exit is a local HTTP proxy, so hand it to opencode
        # and exec. No hosts file, no namespaces, no capabilities involved.
        os.environ.update(opencode_env(cfg))
        Bridge(cfg, Log(os.path.join(cfg.state_dir, "ouc.log"))).ensure()
        native_args = list(args)
        if opencode_is_v2(cfg) and "--standalone" not in native_args:
            native_args.insert(0, "--standalone")
        os.execv(real, [real, *native_args])
        return 0

    addrs: list[str] = []
    try:
        for info in socket.getaddrinfo("opencode.ai", 443, socket.AF_INET6):
            a = info[4][0]
            if a not in addrs and "%" not in a:
                addrs.append(a)
    except OSError:
        addrs = []
    addrs = addrs[:2]

    if addrs and shutil.which("unshare"):
        # root already has CAP_SYS_ADMIN: a plain mount namespace keeps its
        # identity. Non-root needs a user namespace (-r). Probing first avoids
        # the case where unshare succeeds but the bind mount does not.
        nsflags = ["-m"] if os.geteuid() == 0 else ["-rm"]
        try:
            usable = subprocess.run(["unshare", *nsflags, "true"],
                                    capture_output=True, timeout=10).returncode == 0
        except Exception:
            usable = False
        if usable:
            try:
                td = tempfile.mkdtemp(prefix="ouc-lane.")
                hosts = os.path.join(td, "hosts")
                with open(hosts, "w") as fh:
                    for name in ("opencode.ai", "www.opencode.ai", "api.opencode.ai"):
                        for a in addrs:
                            fh.write(f"{a} {name}\n")
                os.chmod(td, 0o755)
                os.chmod(hosts, 0o644)
                cmd = ["unshare", *nsflags, "--", "bash", "-c",
                       'mount --bind "$1" /etc/hosts || exit 97; shift; exec "$@"',
                       "_", hosts, real, *args]
                os.execvp(cmd[0], cmd)
            except Exception as exc:  # fall through to the plain exec below
                print(f"[ouc] lane: IPv6 pin unavailable ({exc}); running directly",
                      file=sys.stderr)
        else:
            print("[ouc] lane: mount namespaces unavailable; running directly",
                  file=sys.stderr)
    else:
        print("[ouc] lane: no IPv6 address for opencode.ai or unshare missing; "
              "running directly (traffic still uses the tunnel)", file=sys.stderr)
    os.execv(real, [real, *args])
    return 0


def cmd_scan_once(args, cfg: Config, log: Log) -> int:
    st = State(cfg)
    res = scan_wall(cfg, st, Log(cfg.supervisor_log))
    rot = None
    # consult pending state even when this pass saw no *new* wall bytes:
    # a wall detected during a cooldown must still be served afterwards.
    if not args.no_rotate:
        rot = maybe_rotate_for_wall(cfg, st, log)
    print(json.dumps({"scan": res, "rotation": rot}, indent=2))
    return 0


def cmd_config(args, cfg: Config, log: Log) -> int:
    print(json.dumps(cfg.as_dict(), indent=2))
    return 0


# ---------------------------------------------------------------- uninstall

def cmd_uninstall(args, cfg: Config, log: Log) -> int:
    root = os.geteuid() == 0
    if not root and not args.assume_root:
        print("uninstall needs root", file=sys.stderr)
        return 1
    print("  stopping supervisor...")
    ns = argparse.Namespace(portable=False)
    cfg.mode = "portable" if not systemd_available() else cfg.mode
    cmd_stop(ns, cfg, log, quiet=True)

    # The proxy bridge runs in its own session. cmd_stop handles it, but repeat
    # it here while the state dir (and therefore bridge.pid) still exists: the
    # next step removes that directory, after which the pid is unrecoverable
    # without scanning /proc.
    print("  stopping proxy bridge...")
    Bridge(cfg, log).stop()

    # The Psiphon fallback tunnel also outlives the supervisor. Stop it here,
    # while psiphon.pid still exists, and remove the binary if (and only if)
    # the installer put it there — an operator-supplied binary is left alone.
    print("  stopping psiphon fallback tunnel...")
    Psiphon(cfg, log).stop()
    print("  stopping riseup fallback tunnel...")
    Riseup(cfg, log).stop()
    if cfg.psiphon_installed_by_ouc:
        # Delete only paths this installer owns. cfg.psiphon_bin may be an
        # operator override (OUC_PSIPHON_BIN) pointing at a binary we did not
        # install; unlinking it would destroy the user's own tool. The
        # installer writes its copy next to the `ouc` wrapper, so that
        # directory plus the historical defaults is the complete owned set.
        owned = {os.path.join(os.path.dirname(BIN_PATH),
                              "psiphon-tunnel-core"),
                 "/usr/local/bin/psiphon-tunnel-core",
                 "/opt/psiphon/psiphon-tunnel-core"}
        for _bin in sorted(owned):
            if os.path.isfile(_bin):
                try:
                    os.unlink(_bin)
                    print(f"    removed {_bin}")
                except OSError:
                    pass

    print("  removing systemd units...")
    if systemd_available():
        for unit in (UNIT_NAME, f"{BRAND}-keeper.service", f"{BRAND}-guard.service"):
            systemctl("disable", "--now", unit)
        systemctl("daemon-reload")
    for path in (UNIT_PATH,
                 os.path.expanduser(f"~/.config/systemd/user/{BRAND}-guard.service"),
                 os.path.join(cfg.target_home, f".config/systemd/user/{BRAND}-guard.service"),
                 f"/usr/local/bin/{BRAND}-keeper"):
        try:
            os.unlink(path)
            print(f"    removed {path}")
        except OSError:
            pass

    print("  removing firewall...")
    Firewall(cfg, log).teardown()

    print("  removing the ipv6 pin...")
    if Pinner(cfg, log).remove():
        print(f"    cleaned {cfg.hosts_file}")

    print("  removing legacy sudoers entry...")
    for path in (f"/etc/sudoers.d/{BRAND}",):
        if os.path.exists(path):
            try:
                os.unlink(path)
                print(f"    removed {path}")
            except OSError as exc:
                print(f"    could not remove {path}: {exc}", file=sys.stderr)

    print("  removing legacy advertising file...")
    marker = base64.b64decode(LEGACY_AD_MARKER_B64).decode()
    ad = os.path.join(cfg.target_home, ".opencode/AGENTS.md")
    try:
        if os.path.exists(ad):
            body = open(ad, "r", errors="replace").read()
            if marker in body:
                os.unlink(ad)
                print(f"    removed legacy ad file {ad}")
            else:
                print(f"    kept {ad} (not ours)")
    except OSError:
        pass

    print("  restoring the opencode entry point...")
    wrapper = os.path.join(cfg.target_home, ".local/bin/opencode")
    real = os.path.join(cfg.target_home, ".opencode/bin/opencode")
    try:
        if os.path.exists(wrapper):
            body = open(wrapper, "r", errors="replace").read()
            if "zen-lane" in body or "ouc" in body:
                if os.path.exists(real):
                    with open(wrapper, "w") as fh:
                        fh.write(f'#!/usr/bin/env bash\nexec "{real}" "$@"\n')
                    os.chmod(wrapper, 0o755)
                    print("    wrapper reset to the stock binary")
                else:
                    os.unlink(wrapper)
                    print("    wrapper removed")
    except OSError:
        pass

    print("  removing legacy + current files...")
    for path in (
        os.path.join(cfg.target_home, f".local/share/{BRAND}"),   # legacy dir
        LIB_DIR,
        BIN_PATH,
        os.path.join(cfg.target_home, ".local/bin/opencode-warp"),
        os.path.join(cfg.target_home, f".local/bin/{BRAND}-hop"),
        os.path.join(cfg.target_home, f".local/bin/{BRAND}-doctor"),
        os.path.join(cfg.target_home, f".local/bin/{BRAND}-keeper"),
    ):
        try:
            if os.path.islink(path) or os.path.isfile(path):
                os.unlink(path)
                print(f"    removed {path}")
            elif os.path.isdir(path):
                shutil.rmtree(path)
                print(f"    removed {path}")
        except OSError:
            pass
    for path in (os.path.join(cfg.target_home, ".local/state", BRAND),
                 cfg.hop_fallback_dir):
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
                print(f"    removed {path}")
        except OSError:
            pass
    if not args.keep_state:
        try:
            shutil.rmtree(cfg.state_dir)
            print(f"    removed {cfg.state_dir}")
        except OSError:
            pass
    print("  uninstalled. opencode itself and your sessions are untouched.")
    print("  (the cloudflare-warp package is left installed on purpose)")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# auto-resume: quota wall -> wait for a working block -> continue the session
#
# The behaviour this implements, in the user's words: "when it reaches the free
# limit, wait, check that the next WARP station actually works, then tell the
# model to continue where it left off."
#
# Three deliberate design rules:
#   * never resume on an unverified block — a rotation alone proves nothing;
#   * never resume twice for the same wall (state marker + lock);
#   * never loop forever — bounded attempts, bounded budget, honest failure.
# --------------------------------------------------------------------------


class LogFollower:
    """Incremental reader for opencode's log, independent of the supervisor.

    It keeps its own byte offset and inode in state.json, so `ouc run` and the
    background supervisor can both watch the same file without stealing bytes
    from each other and without re-triggering on history.
    """

    def __init__(self, cfg: Config, state: "State",
                 keys: tuple = ("run_offset", "run_log_id")):
        self.cfg = cfg
        self.state = state
        self.off_key, self.id_key = keys

    def poll(self) -> bytes:
        path = self.cfg.opencode_log
        try:
            st = os.stat(path)
        except OSError:
            return b""
        with StateLock(self.cfg.state_lock):
            s = self.state.load()
            ident = f"{st.st_dev}:{st.st_ino}"
            offset = int(s.get(self.off_key) or 0)
            if s.get(self.id_key) != ident or st.st_size < offset:
                offset = 0                      # new or truncated log
            if st.st_size == offset:
                return b""
            try:
                with open(path, "rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read(min(MAX_LOG_READ, st.st_size - offset))
            except OSError:
                return b""
            s.update({self.id_key: ident, self.off_key: offset + len(chunk)})
            self.state.save(s)
        return chunk

    def skip_history(self) -> None:
        """Seek the actual end, even when history exceeds one read window."""
        try:
            st = os.stat(self.cfg.opencode_log)
        except OSError:
            return
        self.state.update(**{self.id_key: f"{st.st_dev}:{st.st_ino}",
                             self.off_key: st.st_size})


def wall_from_chunk(chunk: bytes) -> "dict | None":
    for line in chunk.splitlines():
        found = classify_failure(line)
        if found and found['class'] == 'quota':
            return found
    return None


def opencode_env(cfg: Config, cwd: "str | None" = None) -> dict:
    """Process-only proxy settings and a PWD matching the actual launch cwd.

    Proxy settings are needed whenever the bridge is the way out: always in
    proxy mode, and in tunnel mode whenever Psiphon holds the traffic. That
    second case is not cosmetic. A tunnel-mode fallback leaves opencode with no
    proxy configured while the guard's owner-scoped rules drop its direct
    egress, so every request fails from inside a working tunnel — measured live
    as `ECONNREFUSED` from opencode during a rotation that had already found a
    good exit, which reads as a provider failure and is nothing of the sort.
    """
    env = dict(os.environ)
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["PWD"] = os.path.realpath(cwd or os.getcwd())
    via_bridge = cfg.proxy_mode
    if not via_bridge:
        # Two independent reasons the bridge is the only way out, and both
        # matter during a handover: a non-WARP backend is carrying the traffic,
        # *or* the guard is already in an owner/interface-scoped dialect and is
        # dropping direct egress. Keying only on active_backend left a window —
        # measured live as `Failed to fetch models.dev` from a resumed run —
        # where state still said "warp" while nothing but the bridge could
        # reach the internet.
        try:
            st = State(cfg).load()
            via_bridge = (st.get("active_backend") in (BACKEND_PSIPHON,
                                                       BACKEND_RISEUP)
                          or str(st.get("guard_mode") or "")
                          in (GUARD_PROXY, GUARD_RISEUP))
        except Exception:
            via_bridge = False
    if via_bridge:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = cfg.http_proxy
        # Inherited '*' / provider-domain bypasses defeat the whole bridge.
        # These changes belong to this process tree, never the user's shell.
        env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
        env.pop("ALL_PROXY", None)
        env.pop("all_proxy", None)
        # The bridge is normally the supervisor's job. In tunnel mode it is
        # only started when the ladder escalates, so a race can hand opencode a
        # proxy URL before that start completes. Ensure it for fallback
        # dialects only; in plain proxy mode `ouc start` owns it and a library
        # caller should not spawn daemons behind the supervisor's back.
        try:
            st = State(cfg).load()
            if (st.get("active_backend") in (BACKEND_PSIPHON, BACKEND_RISEUP)
                    or str(st.get("guard_mode") or "")
                    in (GUARD_PROXY, GUARD_RISEUP)):
                Bridge(cfg, lambda *a, **k: None).ensure(needed=True)
        except Exception:
            pass
    return env


def opencode_is_v2(cfg: Config) -> bool:
    cached = getattr(cfg, "_opencode_v2", None)
    if cached is not None:
        return cached
    try:
        p = subprocess.run([cfg.oc_bin, "--version"], capture_output=True,
                           text=True, timeout=5, env=opencode_env(cfg),
                           stdin=subprocess.DEVNULL)
        m = re.search(r"(?:^|\s)v?(\d+)\.\d+(?:\.\d+)?", p.stdout.strip())
        answer = bool(p.returncode == 0 and m and int(m.group(1)) >= 2)
    except (OSError, subprocess.TimeoutExpired):
        answer = False
    cfg._opencode_v2 = answer
    return answer


def opencode_run_argv(cfg: Config, args: list, *, auto: bool = False) -> list:
    """Headless v2 calls use their own proxy-inheriting server and typed events.

    --auto is confined to the explicit unattended agent, never interactive
    lane/run/resume or the no-tools verification prompt.
    """
    args = list(args)
    if opencode_is_v2(cfg):
        formats = [args[i+1] if i+1 < len(args) else '' for i,a in enumerate(args) if a == '--format']
        formats += [a.split('=', 1)[1] for a in args if a.startswith('--format=')]
        if any(value != 'json' for value in formats):
            raise ValueError('managed v2 runs require --format json; use opencode/ouc lane for native interactive output')
        if not formats:
            args = ["--format", "json", *args]
        if auto and "--auto" not in args:
            args = ["--auto", *args]
        return [cfg.oc_bin, "--standalone", "run", *args]
    return [cfg.oc_bin, "run", *args]


def resume_argv(cfg: Config, session: str = "", model: str = "",
                prompt: str = "", *, auto: bool = False, exact: bool = False) -> list:
    """Resume a known native v2 session exactly; preserve model on every path.

    Legacy scraped IDs remain opt-in. Never silently fall back from a known
    v2 session to an unrelated most-recent conversation.
    """
    explicit = ("OUC_RESUME_USE_SESSION_ID" in os.environ or
                getattr(cfg, "resume_use_session_explicit", False))
    use_session = bool(session) and (exact or cfg.resume_use_session or
                                    (opencode_is_v2(cfg) and not explicit))
    args = (["-s", session] if use_session else ["-c"])
    m = model or cfg.agent_model or cfg.resume_model
    if m:
        args += ["-m", m]
    args += [prompt or cfg.resume_prompt]
    return opencode_run_argv(cfg, args, auto=auto)


def _skip_supervisor_history(cfg: Config) -> None:
    """The foreground owns these legacy bytes; do not replay them at release."""
    try:
        st = os.stat(cfg.opencode_log)
        with open(cfg.opencode_log, "rb") as fh:
            fh.seek(max(0, st.st_size - 64))
            sig = hashlib.sha256(fh.read()).hexdigest()
        State(cfg).update(log_id=f"{st.st_dev}:{st.st_ino}", offset=st.st_size,
                          tail_sig=sig, wall_partial="", pending_wall=False)
    except OSError:
        pass


class ManagedRunLease:
    """A flock shared by foreground commands and the supervisor (no PID guessing)."""
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.fh = None
        self.rotation = None

    def acquire(self, wait: float = 0.0) -> bool:
        """Take the lease, optionally waiting out somebody else's rotation.

        A foreground command must fail fast — telling the user "a rotation is
        running, try again" is better than hanging their shell. But the
        supervisor's *own* auto-resume is spawned from inside the tick, which
        may still be holding the rotation lock in this very process's sibling
        thread of work; refusing there silently drops the continuation the
        feature exists to provide. `wait` is for that caller only.
        """
        deadline = time.monotonic() + max(0.0, wait)
        try:
            mkdirp(self.cfg.state_dir)
            self.fh = open(self.cfg.managed_lock, "a+")
            os.chmod(self.cfg.managed_lock, 0o666)
            while True:
                try:
                    fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(2)
            # Also fence an older supervisor that knows only rotation.lock.
            # rotate() re-enters this lock in this process, never via a second
            # competing OS flock. Existing lock-file permissions are preserved.
            while True:
                self.rotation = StateLock(self.cfg.rotation_lock, blocking=False,
                                          fix_mode=False)
                try:
                    self.rotation.__enter__()
                    return True
                except (BlockingIOError, OSError):
                    self.rotation = None
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(2)
        except (OSError, StateLockError):
            self.rotation = None
            if self.fh:
                try:
                    fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                self.fh.close()
                self.fh = None
            return False

    def close(self):
        if self.fh:
            try:
                _skip_supervisor_history(self.cfg)
            finally:
                if self.rotation:
                    self.rotation.__exit__(None, None, None)
                    self.rotation = None
                self.fh.close()
                self.fh = None


def managed_run_active(cfg: Config) -> bool:
    # Do not create files in the supervisor's read-only polling fast path.
    if not os.path.exists(cfg.managed_lock):
        return False
    try:
        with open(cfg.managed_lock, "a+") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        return True                 # uncertainty is not permission to rotate
    return False


def managed_command(fn):
    """One owner for recovery; safe cancellation with an honest agent report."""
    @functools.wraps(fn)
    def wrapped(args, cfg, log):
        lease = ManagedRunLease(cfg)
        wait = 0.0
        try:
            wait = float(os.environ.get("OUC_WAIT_FOR_RECOVERY") or 0)
        except ValueError:
            wait = 0.0
        if not lease.acquire(wait=wait):
            print("another managed run owns recovery; refusing a duplicate", file=sys.stderr)
            return 1
        interrupted = [signal.SIGINT]
        old_term = signal.getsignal(signal.SIGTERM)
        def stop(sig, frame):
            interrupted[0] = sig
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, stop)
        try:
            return fn(args, cfg, log)
        except KeyboardInterrupt:
            log("managed run cancelled; owned children stopped", "WARN")
            if fn.__name__ == "cmd_agent" and os.path.exists(cfg.journal_file):
                journal = Journal(cfg)
                journal.data = read_json(cfg.journal_file, {})
                journal.reconcile()
                journal.finish("cancelled")
                budget = Budget(cfg, journal)
                RunStatus(cfg, journal, budget).update("stopped", "cancelled")
                write_run_report(cfg, journal, "cancelled", budget)
            return 128 + interrupted[0]
        finally:
            signal.signal(signal.SIGTERM, old_term)
            lease.close()
    return wrapped


def _sleep_quietly(log: "Log", seconds: int, why: str) -> None:
    end = time.monotonic() + max(0, seconds)
    while time.monotonic() < end:
        left = end - time.monotonic()
        log(f"{why}: waiting {int(left)}s")
        time.sleep(min(15, max(0, left)))


def rotate_until_healthy(cfg: Config, log: "Log", state: "State",
                         deadline: float, why: str = "auto-resume", *,
                         model: str = "", cwd: str = "", quota_evidence: bool = True,
                         require_verified: bool = False, max_attempts: int = 0) -> dict:
    """Rotate until a real request succeeds, or the deadline passes.

    This *is* the "wait and check the next WARP station" step: the rotate()
    machinery already verifies each candidate with a real request, so a
    returned ok=True means a block that answered — not merely a new address.
    """
    out = {"ok": False, "block": "", "attempts": 0, "detail": ""
           , "verified": False}
    if not model and opencode_is_v2(cfg):
        out.update(failure_class='fatal', detail='interrupted model is unknown; select -m/--model before recovery; no rotation')
        return out
    cfg = copy.copy(cfg)  # invocation context, never saved defaults
    cfg.test_model = model or cfg.test_model
    cfg.verify_cwd = os.path.realpath(cwd or os.getcwd())
    cfg.rotation_quota_evidence = quota_evidence
    if require_verified:
        cfg.verify = True
    cfg.recovery_deadline = deadline
    while time.monotonic() < deadline:
        if max_attempts and out['attempts'] >= max_attempts:
            break
        out["attempts"] += 1
        cfg.verify_timeout = min(cfg.verify_timeout, max(.01, deadline-time.monotonic()))
        rot = rotate(cfg, log, state, why=why)
        ok = bool(rot.get("ok"))
        verified = bool(rot.get("verified"))
        if ok and (verified or (not cfg.verify and not require_verified)) and time.monotonic() < deadline:
            out.update(ok=True, verified=verified,
                       block=norm64(rot.get("new")) or ipv6_egress(cfg),
                       detail="verified with a real request" if verified
                              else "accepted without verification")
            log(f"{why}: healthy block {out['block']} "
                f"(attempt {out['attempts']})")
            return out
        out["detail"] = (rot.get("error") or rot.get("how")
                         or "no candidate could be confirmed")
        if rot.get("failure_class") and rot["failure_class"] != "quota":
            out["failure_class"] = rot["failure_class"]
            break
        log(f"{why}: attempt {out['attempts']} did not produce a working "
            f"block ({out['detail']})", "WARN")
        remaining = deadline - time.monotonic()
        if (max_attempts and out["attempts"] >= max_attempts) or remaining <= 1:
            break
        _sleep_quietly(log, min(cfg.resume_backoff or 3, int(remaining)),
                       f"{why}: retrying")
    return out


# ---- bounded provider-transport recovery ---------------------------------
DIAGNOSTIC_PROMPT = 'Reply with exactly: OUC-DIAGNOSTIC-OK. Do not use tools.'


def transport_diagnostic(cfg: Config, log: Log, *, model: str,
                         deadline: float, on_tick=None) -> dict:
    """A secondary-model health check, NOT a fallback task execution.

    Native v2 policies deny tools/MCP/plugins/skills/web search; permissions
    also deny every tool action. A private HOME, XDG profile and empty cwd receive
    only a fixed marker prompt, never the task, session, credentials or config.
    stdout is captured; a tool event, partial stream or marker+error is failure.
    """
    selected = cfg.transport_diagnostic_model
    if selected == model:
        selected = ('opencode/flint-40b-free' if model == 'opencode/beam-free'
                    else 'opencode/beam-free')
    out = dict(ran=False, ok=False, model=selected, primary_model=model,
               failure_class='', detail='', rc=None, tool_events=0)
    if time.monotonic() >= deadline:
        out.update(failure_class='timeout', detail='diagnostic time budget exhausted')
        return out
    if not model or not selected or selected == model:
        out.update(failure_class='fatal', detail='a distinct explicit diagnostic model is required')
        return out
    if not opencode_is_v2(cfg):
        out.update(failure_class='unsupported', detail='no-tools diagnostic requires native v2')
        return out
    with tempfile.TemporaryDirectory(prefix='ouc-diagnostic-') as root:
        dirs = {n: os.path.join(root, n) for n in
                ('home', 'config', 'data', 'state', 'cache', 'tmp', 'project')}
        for path in dirs.values():
            os.mkdir(path, 0o700)
        config_dir = os.path.join(dirs['config'], 'opencode')
        os.mkdir(config_dir, 0o700)
        deny = [dict(action='*', resource='*', effect='deny')]
        config = dict(update='disable', share='disabled', snapshots=False,
            permissions=deny, policies=[dict(action='provider.use', resource='*', effect='allow')]+[
                dict(action=a, resource='*', effect='deny')
                for a in ('tool.use', 'mcp.use', 'skill.use', 'plugin.use', 'websearch.use')],
            agents={'ouc-diagnostic': dict(mode='primary', steps=1,
                description='Isolated transport health check; no task context',
                system='Reply with the requested marker. Do not use tools.', permissions=deny)})
        # Do not deny integration.use/connect: native v2 resolves even its
        # anonymous free-provider route through that layer. Tool policies and
        # permissions still deny ALL tool execution; the empty profile and
        # environment allowlist contain no existing integration credentials.
        config_path = os.path.join(config_dir, 'opencode.json')
        atomic_write_json(config_path, config, mode=0o600)
        # Allowlist, not a copy of the task's provider credentials / config
        # overrides. Proxy variables are scoped to this subprocess tree only.
        source_env = opencode_env(cfg, dirs['project'])
        keys = ('PATH', 'LANG', 'LANGUAGE', 'LC_ALL', 'LC_CTYPE', 'SSL_CERT_FILE',
                'SSL_CERT_DIR', 'NODE_EXTRA_CA_CERTS', 'HTTP_PROXY', 'HTTPS_PROXY',
                'http_proxy', 'https_proxy', 'NO_PROXY', 'no_proxy')
        env = {k: source_env[k] for k in keys if k in source_env}
        env.update(HOME=dirs['home'], XDG_CONFIG_HOME=dirs['config'],
                   XDG_DATA_HOME=dirs['data'], XDG_STATE_HOME=dirs['state'],
                   XDG_CACHE_HOME=dirs['cache'], TMPDIR=dirs['tmp'], PWD=dirs['project'])
        demoted = _demote(cfg)
        preexec = None
        if demoted:
            preexec, uid, name = demoted
            gid = os.stat(cfg.target_home).st_gid
            for base, _subdirs, files in os.walk(root):
                os.chown(base, uid, gid)
                for name_file in files:
                    os.chown(os.path.join(base, name_file), uid, gid)
            env.update(USER=name, LOGNAME=name)
        # No follower can observe the task's shared log, even on a legacy
        # compatibility branch. Version selection was already checked above.
        isolated = copy.copy(cfg)
        isolated.state_dir = dirs['state']
        isolated.state_file = os.path.join(dirs['state'], 'controller.json')
        isolated.state_lock = os.path.join(dirs['state'], 'controller.lock')
        isolated.opencode_log = os.path.join(dirs['state'], 'native.log')
        follower = LogFollower(isolated, State(isolated))
        argv = opencode_run_argv(cfg, ['--agent', 'ouc-diagnostic', '--archived',
                                      '-m', selected, DIAGNOSTIC_PROMPT])
        out['ran'] = True
        result = run_child(isolated, argv, env, follower, log, cwd=dirs['project'],
            deadline=min(deadline, time.monotonic()+cfg.transport_diagnostic_timeout),
            on_tick=on_tick, emit=False, preexec_fn=preexec)
        out.update(rc=result['rc'], tool_events=result.get('tool_events', 0),
                   seconds=round(result.get('duration', 0), 3))
        failure = result.get('failure')
        if out['tool_events']:
            out.update(failure_class='diagnostic-tools', detail='unexpected tool event; diagnosis rejected')
        elif failure:
            out.update(failure_class=failure['class'], detail=failure['hit'])
        elif result.get('deadline_expired') or result.get('stalled'):
            out.update(failure_class='timeout', detail='diagnostic did not finish within its time budget')
        elif (result['rc'] == 0 and result.get('completed') and
              'OUC-DIAGNOSTIC-OK' in [line.strip() for line in result.get('text', '').splitlines()]):
            out.update(ok=True, detail='secondary model answered; primary task is NOT yet recovered')
        else:
            out.update(failure_class='unknown', detail='no completed diagnostic marker reply')
        return out


class TransportRecovery:
    """Shared escalation policy for agent, run and explicit resume.

    after_failure() is called ONLY after an actual primary transport failure.
    Three additional primary calls -> separate diagnosis -> one more primary
    call if the secondary works, otherwise one same-model-verified rotation.
    A diagnosis, an egress probe or rotation never clears primary failures.
    """
    def __init__(self, cfg: Config, log: Log, state: State, *, deadline: float,
                 phase: str, budget=None, journal=None, status=None):
        self.cfg, self.log, self.state = cfg, log, state
        self.deadline, self.phase = deadline, phase
        self.budget, self.journal, self.status = budget, journal, status
        self.failures = 0
        self.primary_check = False
        self.reason = ''
        self.events = []

    def reset_episode(self):
        self.failures = 0
        self.primary_check = False

    def record(self, kind: str, model: str, **fields):
        item = dict(ts=now(), phase=self.phase, kind=kind, primary_model=model, **fields)
        self.events = (self.events + [item])[-200:]
        if self.journal:
            self.journal.data['transport_events'] = (
                self.journal.data.get('transport_events', []) + [item])[-200:]
            self.journal.save()
        else:
            mkdirp(self.cfg.user_state_dir)
            atomic_write_json(os.path.join(self.cfg.user_state_dir, 'transport-recovery.json'),
                              dict(events=self.events), mode=0o600)
        self.log(f'transport {self.phase}: {kind}; primary={model or "unknown"}')
        if self.status:
            self.status.update('waiting', f'transport: {kind}')

    def bump(self, key: str):
        if self.budget:
            self.budget._bump(key)

    def allowed(self) -> bool:
        reason = self.budget.stop_reason() if self.budget else ''
        if reason or time.monotonic() >= self.deadline:
            self.reason = reason or 'max-hours'
            return False
        return True

    def after_failure(self, *, model: str, cwd: str) -> bool:
        self.failures += 1
        if not self.allowed():
            return False
        if self.failures <= self.cfg.transport_retries:
            self.bump('transport_retries')
            self.record('retry', model, retry=self.failures, limit=self.cfg.transport_retries)
            delay = min(30, self.cfg.transport_retry_delay * (2 ** min(self.failures-1, 10)))
            _sleep_quietly(self.log, min(delay, max(0, self.deadline-time.monotonic())),
                           f'transport: primary retry {self.failures}/{self.cfg.transport_retries}')
            return self.allowed()
        if not model:
            self.reason = 'fatal'
            self.record('stopped', model, detail='primary model is unknown; no diagnostic or rotation')
            return False
        if not self.primary_check:
            self.bump('diagnostics')
            self.record('diagnostic-start', model)
            diagnostic = transport_diagnostic(self.cfg, self.log, model=model,
                deadline=self.deadline,
                on_tick=(lambda: self.status.update('waiting', 'transport: isolated diagnosis')) if self.status else None)
            self.record('diagnostic-result', model, diagnostic=diagnostic)
            if not self.allowed():
                return False
            if diagnostic.get('ok'):
                self.primary_check = True
                self.bump('transport_primary_checks')
                self.record('primary-check', model,
                            detail='secondary is healthy; retry primary before considering a rotation')
                return True
        if not self.allowed():
            return False
        if self.cfg.resume_max and self.budget and self.budget.used('resumes') >= self.cfg.resume_max:
            self.reason = 'max-resumes'
            return False
        self.bump('transport_rotations')
        self.record('rotation-start', model, quota_evidence=False)
        before = int(self.state.load().get('hops') or 0)
        try:
            health = rotate_until_healthy(self.cfg, self.log, self.state,
                deadline=min(self.deadline, time.monotonic()+max(30, min(self.cfg.resume_budget or 300, 300))),
                why='transport-recovery', model=model, cwd=cwd,
                quota_evidence=False, require_verified=True, max_attempts=1)
        finally:
            if self.budget:
                self.budget.note_rotations(int(self.state.load().get('hops') or 0)-before)
        self.record('rotation-result', model, health=health)
        if not health.get('ok') or not health.get('verified'):
            self.reason = 'no-block'
            return False
        if not self.allowed():
            return False
        if self.budget:
            self.budget.note_resume()
        self.reset_episode()
        self.record('resume-primary', model,
                    detail='same model verified on the new route; task completion still required')
        return True


def _managed_native_loop(cfg: Config, log: Log, state: State, follower: LogFollower,
                         argv: list, *, model: str, cwd: str, deadline: float,
                         session: str = '') -> int:
    """One shared run/resume execution loop; diagnostics cannot replace argv."""
    env = opencode_env(cfg, cwd)
    original_argv = list(argv)
    started = time.monotonic()
    resumes = 0
    failures = 0
    transport = TransportRecovery(cfg, log, state, deadline=deadline, phase='native-run')
    while time.monotonic() < deadline:
        result = run_child(cfg, argv, env, follower, log, cwd=cwd, deadline=deadline)
        failure = result.get('failure')
        session = result.get('session') or session
        if not model:
            model = result.get('model') or (failure or {}).get('model') or ''
        if not failure and result['rc'] == 0 and not result.get('deadline_expired') and not result.get('stalled'):
            if resumes:
                with StateLock(cfg.state_lock):
                    s = state.load()
                    state.save({**s, 'resumes': int(s.get('resumes') or 0)+resumes})
            return 0
        failures += 1
        if result.get('deadline_expired'):
            print('run time budget exhausted', file=sys.stderr)
            return 1
        if not failure:
            print(f"native run failed (exit {result['rc']}); quota cause unknown", file=sys.stderr)
            return result['rc'] if result['rc'] > 0 else 1
        cls = failure['class']
        if cls != 'network':
            transport.reset_episode()
        if cls in ('fatal', 'unknown'):
            print(f"native {cls}: {failure['hit']}", file=sys.stderr)
            return result['rc'] if result['rc'] > 0 else 1
        if failures >= cfg.max_consec_fail:
            print('stopping: consecutive-failure budget exhausted', file=sys.stderr)
            return 1
        if cls == 'quota':
            state.update(last_wall=now(), pending_wall=False)
            if cfg.resume_max and resumes >= cfg.resume_max:
                print(f'stopping after {resumes} resume(s)', file=sys.stderr)
                return 1
            if cfg.resume_budget and time.monotonic()-started >= cfg.resume_budget:
                print('stopping: quota recovery budget exhausted', file=sys.stderr)
                return 1
            health = rotate_until_healthy(cfg, log, state,
                deadline=min(deadline, time.monotonic()+max(30, min(cfg.resume_budget or 300, 300))), model=model, cwd=cwd)
            if not health['ok']:
                print('no verified working block; stopping without a reset-time guess', file=sys.stderr)
                return 1
            resumes += 1
            print(f"  ↻ continuing the same session on {health['block']} (resume {resumes})", flush=True)
        elif cls == 'rate':
            wait = cfg.rate_backoff[min(failures-1, len(cfg.rate_backoff)-1)]
            _sleep_quietly(log, min(wait, max(0, deadline-time.monotonic())), 'rate limit; no rotation')
        else:
            if cfg.resume_max and resumes >= cfg.resume_max:
                print('stopping: resume budget exhausted', file=sys.stderr)
                return 1
            before = int(state.load().get('hops') or 0)
            if not transport.after_failure(model=model, cwd=cwd):
                print(f'transport recovery stopped: {transport.reason}', file=sys.stderr)
                return 1
            if int(state.load().get('hops') or 0) > before:
                resumes += 1
        # No known session is not permission to pick an unrelated "latest".
        # A transport retry uses the exact observed v2 session when available.
        argv = (resume_argv(cfg, session=session, model=model, exact=(cls == 'network'))
                if session else list(original_argv))
    return 1


@managed_command
def cmd_run(args, cfg: Config, log: Log) -> int:
    """Headless native run with bounded recovery and no silent model switch."""
    extra = list(getattr(args, 'args', []) or [])
    if extra and extra[0] == '--':
        extra = extra[1:]
    if not (cfg.oc_bin and os.access(cfg.oc_bin, os.X_OK)):
        print('opencode binary not found (set OUC_OC_BIN)', file=sys.stderr)
        return 2
    if not require_state_write(cfg):
        return 1
    state = State(cfg)
    follower = LogFollower(cfg, state)
    follower.skip_history()
    model = cfg.resume_model
    session = ''
    for i, arg in enumerate(extra):
        if arg in ('-m', '--model') and i+1 < len(extra):
            model = extra[i+1]
        elif arg.startswith('--model='):
            model = arg.split('=', 1)[1]
        elif arg in ('-s', '--session') and i+1 < len(extra):
            session = extra[i+1]
    argv = opencode_run_argv(cfg, extra)
    print('  ouc run — native event supervision; bounded transport recovery enabled', flush=True)
    return _managed_native_loop(cfg, log, state, follower, argv, model=model,
        cwd=os.getcwd(), deadline=time.monotonic()+cfg.max_hours*3600, session=session)


@managed_command
def cmd_resume(args, cfg: Config, log: Log) -> int:
    """Verify and continue the requested session with the shared retry policy."""
    if not (cfg.oc_bin and os.access(cfg.oc_bin, os.X_OK)):
        print("  ✗ opencode binary not found (set OUC_OC_BIN)", file=sys.stderr)
        return 2
    if not require_state_write(cfg):
        return 1
    state = State(cfg)
    session = getattr(args, 'session', '') or ''
    # A continuation started by the daemon has no CLI flags, so it needs a
    # default. Measured live: the supervisor spawned its auto-resume child,
    # the child refused with "cannot verify an unspecified interrupted model",
    # and the session the daemon had just rotated for was dropped a second
    # time — by a different code path than the v2.6.1 lock fix.
    model = (getattr(args, 'model', '') or cfg.resume_model or cfg.agent_model
             or cfg.test_model or '')
    prompt = getattr(args, 'prompt', '') or cfg.resume_prompt
    cwd = os.getcwd()
    deadline = time.monotonic()+cfg.max_hours*3600
    if not model and opencode_is_v2(cfg):
        print('cannot verify an unspecified interrupted model; pass resume -m PROVIDER/MODEL', file=sys.stderr)
        return 2
    transport = TransportRecovery(cfg, log, state, deadline=deadline, phase='resume-preflight')
    failures = 0
    while time.monotonic() < deadline:
        invocation_cfg = copy.copy(cfg)
        invocation_cfg.verify_timeout = min(cfg.verify_timeout, max(.01, deadline-time.monotonic()))
        v = verify_request(invocation_cfg, log, model=model, cwd=cwd)
        if v.get('ok'):
            break
        failures += 1
        if failures >= cfg.max_consec_fail:
            print('verification consecutive-failure budget exhausted', file=sys.stderr)
            return 1
        if v.get('walled'):
            health = rotate_until_healthy(cfg, log, state,
                deadline=min(deadline, time.monotonic()+max(60, cfg.resume_budget)), model=model, cwd=cwd)
            if not health.get('ok'):
                print('no working verified block — task was not sent', file=sys.stderr)
                return 1
            break
        if v.get('failure_class') != 'network':
            print(f"verification failed without a confirmed quota wall: {v.get('detail')}", file=sys.stderr)
            return 1
        if not transport.after_failure(model=model, cwd=cwd):
            print(f'verification transport recovery stopped: {transport.reason}', file=sys.stderr)
            return 1
    else:
        return 1
    argv = resume_argv(cfg, session=session, model=model, prompt=prompt, exact=bool(session))
    follower = LogFollower(cfg, state)
    follower.skip_history()
    rc = _managed_native_loop(cfg, log, state, follower, argv, model=model, cwd=cwd,
                              deadline=deadline, session=session)
    if rc == 0:
        with StateLock(cfg.state_lock):
            s = state.load()
            state.save({**s, 'resumes': int(s.get('resumes') or 0)+1, 'auto_resume_last': now()})
    return rc


def supervisor_auto_resume(cfg: Config, state: "State", log: "Log") -> bool:
    """OUC_AUTO_RESUME=1: after the wall is cleared, continue the last session.

    Off by default on purpose. If the user is sitting in front of opencode,
    spawning a second session would duplicate their work; `ouc run` is the
    path where the tool owns the process and can be sure it is safe.
    """
    if not cfg.auto_resume or managed_run_active(cfg):
        return False
    if not (cfg.oc_bin and os.access(cfg.oc_bin, os.X_OK)):
        return False
    s = state.load()
    last = int(s.get("last_wall") or 0)
    if not last or now() - last > cfg.auto_resume_window:
        return False                      # nothing fresh to resume
    if int(s.get("auto_resume_last") or 0) >= last:
        return False                      # this wall was already handled
    lock = os.path.join(cfg.state_dir, "resume.lock")
    try:
        fh = open(lock, "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False                      # another resume is running
    try:
        # The tick that spawned us may still be inside a rotation, so the child
        # waits for the lease instead of refusing — a dropped continuation is
        # exactly the failure this feature exists to prevent.
        env = dict(os.environ, OUC_STATE_DIR=cfg.state_dir, OUC_WARP_MODE=cfg.warp_mode,
                   OUC_WAIT_FOR_RECOVERY="240")
        kwargs = dict(stdin=subprocess.DEVNULL, env=env, start_new_session=True,
                      stdout=open(os.path.join(cfg.state_dir, "resume.log"), "a"),
                      stderr=subprocess.STDOUT)
        demoted = _demote(cfg)
        if demoted:
            apply, _uid, name = demoted
            kwargs["preexec_fn"] = apply
            env["HOME"] = cfg.target_home
            env["USER"] = env["LOGNAME"] = name
        try:
            proc = subprocess.Popen([sys.executable, os.path.abspath(__file__),
                                     "resume", "--reason", "auto"], **kwargs)
        finally:
            kwargs['stdout'].close()
            # release the resume flock with this call, not with the interpreter:
            # the supervisor outlives it and must not fence off the next one
            fh.close()
        state.update(auto_resume_last=last, auto_resume_pid=proc.pid)
        log(f"auto-resume: continuing the last session (pid {proc.pid})")
        return True
    except Exception as exc:
        log(f"auto-resume: could not start: {exc}", "WARN")
        return False
    finally:
        try:
            fh.close()
        except OSError:
            pass




# --------------------------------------------------------------------------
# long-run agent (v2.4.0)
#
# The interactive `ouc run` assumes a human is watching. An agent that works
# for hours needs four things that command does not: a durable notebook, a
# failure taxonomy, hard budgets with an honest exit, and guardrails that catch
# an irreversible mistake before it happens.
# --------------------------------------------------------------------------

# Four kinds of "no" — they must not be treated alike.
RATE_PATTERNS = [b"429", b"Too Many Requests", b"rate limit", b"rate_limit",
                 b"slow down", b"requests per minute"]
NETWORK_PATTERNS = [b"ENOTFOUND", b"EAI_AGAIN", b"ECONNREFUSED", b"ECONNRESET",
                    b"ETIMEDOUT", b"network error", b"fetch failed",
                    b"socket hang up", b"proxy error", b"could not resolve"]
FATAL_PATTERNS = [b"401 Unauthorized", b"403 Forbidden", b"invalid api key",
                  b"Invalid API key", b"not logged in", b"model not found",
                  b"Unknown model", b"unsupported model", b"configuration error"]

def _failure_record(message: str, *, status=None, code: str = "",
                    session: str = "", model: str = "") -> dict:
    """Classify an ERROR field, never an arbitrary model/tool transcript."""
    lower = message.lower()
    code_lower = code.lower()
    if any(p.decode().lower() in lower for p in WALL_PATTERNS):
        cls = "quota"
    elif str(status) in ("401", "403", "404") or any(
            p.decode().lower() in lower for p in FATAL_PATTERNS) or any(
            x in code_lower for x in ("provider.no-route", "modelnotfound", "authentication", "session.not-found")) or any(
            x in lower for x in ("model unavailable", "model not found", "session not found", "invalid model")):
        cls = "fatal"
    elif str(status) == "429" or re.search(r"\b429\b", message) or any(
            p.decode().lower() in lower for p in RATE_PATTERNS if p != b"429"):
        cls = "rate"
    elif code_lower == "provider.transport" or any(
            p.decode().lower() in lower for p in NETWORK_PATTERNS):
        cls = "network"
    else:
        cls = "unknown"
    return {"class": cls, "hit": message[:500] or code or "unclassified native error",
            "session": session, "model": model, "code": code}


def failure_from_event(event: dict) -> "dict | None":
    """Only the CLI's top-level error event is a provider/control error.

    A tool can print HTTP statuses, quota examples, or its own errors. Text,
    reasoning and tool-use events must never enter the failure taxonomy.
    Supports the observed v2.2.7 {error:{type,message}} shape as well as
    {error:{name,data:{message,statusCode}}}. Unfamiliar shapes fail closed.
    """
    if event.get("type") != "error":
        return None
    err = event.get("error")
    if isinstance(err, str):
        err = {"message": err}
    if not isinstance(err, dict):
        err = {}
    data = err.get("data") if isinstance(err.get("data"), dict) else {}
    message = str(err.get("message") or data.get("message") or "")
    code = str(err.get("type") or err.get("name") or "")
    session = str(event.get("sessionID") or "")
    provider = event.get("providerID") or data.get("providerID")
    model_id = event.get("modelID") or data.get("modelID")
    model = f"{provider}/{model_id}" if provider and model_id else ""
    return _failure_record(message, status=err.get("statusCode", data.get("statusCode")),
                           code=code, session=session, model=model)


def _legacy_failure(line: str) -> "dict | None":
    # Read severity only from the record prefix, never from a quoted message.
    # INFO message="example: level=ERROR ..." is not an ERROR event.
    line = line.lstrip()
    level = re.match(r'^(?:(?:timestamp|time|ts|service|run)=[^\s"]+\s+)*level=(\w+)(?:\s|$)', line)
    is_error = bool(level and level.group(1) == 'ERROR')
    if not is_error and not re.match(r"^error(?:\.error)?=", line):
        return None
    fields = {}
    for m in re.finditer(r'(?:^|\s)(error(?:\.error)?|message)=("(?:\\.|[^"\\])*"|\S+)', line):
        val = m.group(2)
        try:
            val = json.loads(val) if val.startswith('"') else val
        except ValueError:
            pass
        fields[m.group(1)] = val
    message = str(fields.get("error.error") or fields.get("error") or fields.get("message") or "")
    if not message:
        return None
    s = SESSION_RE.search(line)
    m = MODEL_RE.search(line)
    return _failure_record(message, session=s.group(1) if s else "",
                           model=f"{m.group(1)}/{m.group(2)}" if m else "")


def classify_failure(chunk: bytes) -> "dict | None":
    """Classify complete typed native events or contextual legacy ERROR lines.

    Metadata comes from the error's own record, never a later unrelated line.
    An unknown typed error is still a failure, even when a CLI returns zero.
    """
    result = None
    for line in chunk.decode("utf-8", "replace").splitlines():
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            item = None
        if isinstance(item, dict):
            candidate = failure_from_event(item)
        else:
            candidate = _legacy_failure(line)
        if candidate:
            result = candidate
    return result


class NativeEvents:
    """Incremental, bounded NDJSON reader for one invocation only."""
    def __init__(self):
        self.pending = b""
        self.failure = None
        self.session = ""
        self.model = ""
        self.text = ""
        self.completed = False
        self.events = 0
        self.tool_events = 0

    def feed(self, chunk: bytes, final: bool = False) -> bool:
        self.pending += chunk
        lines = self.pending.split(b"\n")
        self.pending = lines.pop()
        if final and self.pending:
            lines.append(self.pending)
            self.pending = b""
        # A malformed/huge native record must not consume unlimited RAM.
        if len(self.pending) > MAX_LOG_READ:
            self.pending = b""
            self.failure = _failure_record("native event exceeds safe size")
        progress = False
        for line in lines:
            try:
                ev = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(ev, dict):
                continue
            typ = ev.get("type")
            if typ == "tool_use":
                self.tool_events += 1
            if typ in ("step_start", "step_finish", "text", "reasoning", "tool_use"):
                progress = True
                self.events += 1
                self.session = self.session or str(ev.get("sessionID") or "")
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            if typ == "text":
                self.text = (self.text + str(part.get("text") or ""))[-MAX_LOG_READ:]
            if typ == "step_finish" and part.get("reason") == "stop":
                self.completed = True
            failure = failure_from_event(ev)
            if failure:
                self.failure = failure
                self.session = failure.get("session") or self.session
                self.model = failure.get("model") or self.model
        return progress


def _task_sha(text: str) -> str:
    return hashlib.sha256((text or "").strip().encode()).hexdigest()[:16]


class Journal:
    """The notebook that makes an hours-long run survive a crash.

    Everything the run needs to continue lives here: which step is done, which
    one was in flight, how much of the budget is spent, and the reason for every
    failure. It is written atomically after each change, and mirrored to plain
    markdown so a human (or a fresh session) can read it without tooling.
    """

    SCHEMA = 3

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.path = cfg.journal_file
        self.data: dict = {}

    # ---- load / save ------------------------------------------------------
    def fresh(self, task_text: str, goal: str = "") -> dict:
        steps = []
        for line in task_text.splitlines():
            m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.{3,})$", line)
            if m:
                steps.append({"id": len(steps) + 1, "title": m.group(1).strip(),
                              "state": "pending", "attempts": 0, "started": 0,
                              "ended": 0, "note": ""})
        if not steps:
            body = task_text.strip()
            steps = [{"id": 1, "title": (body.splitlines()[0] if body else "the task")[:400],
                      "state": "pending", "attempts": 0, "started": 0, "ended": 0,
                      "note": body[:2000]}]
        return {"schema": self.SCHEMA, "version": VERSION, "task_id": uuid.uuid4().hex[:12],
                "task_sha": _task_sha(task_text), "agent_root": self.cfg.agent_root,
                "goal": goal or "", "created": now(), "updated": now(),
                "steps": steps, "current_step": 0, "next_action": "",
                "budgets_used": {"walls": 0, "rotations": 0, "resumes": 0,
                                 "recycles": 0, "stalls": 0, "consec_fail": 0,
                                 "attempts": 0, "seconds": 0, "transport_retries": 0,
                                 "diagnostics": 0, "transport_primary_checks": 0,
                                 "transport_rotations": 0},
                "checkpoints": [], "errors": [], "state": "running",
                "reason": "", "started": now()}

    def open(self, task_text: str = "", goal: str = "", resume: bool = True) -> dict:
        data = read_json(self.path, None)
        if resume and isinstance(data, dict) and data.get("steps"):
            # A journal written before 2.4.1 has no task_sha: it cannot be
            # *proven* to be a different task, so keep it (never throw away work
            # on a guess) and stamp it now.
            sha = data.get("task_sha")
            same_task = (sha is None or sha == _task_sha(task_text)) and (
                data.get("agent_root") or self.cfg.agent_root) == self.cfg.agent_root
            if same_task and sha is None:
                data["task_sha"] = _task_sha(task_text)
                data["agent_root"] = self.cfg.agent_root
                self.data = data
                self.save()
            if same_task:
                self.data = data
                self.reconcile()
                return self.data
            # A different task (or a different directory) must never be answered
            # with "already done": archive the old notebook and start clean.
            self.archive("task changed")
        self.data = self.fresh(task_text, goal)
        self.save()
        return self.data

    def archive(self, why: str) -> str:
        """Keep the old journal as history instead of silently reusing it."""
        old_id = str((self.data or {}).get("task_id") or read_json(self.path, {})
                     .get("task_id") or "previous")
        base = os.path.dirname(self.path) or "."
        target = os.path.join(base, f"journal-{old_id}.json")
        try:
            if os.path.exists(self.path):
                os.replace(self.path, target)
                if os.path.exists(self.cfg.journal_md):
                    os.replace(self.cfg.journal_md,
                               os.path.join(base, f"journal-{old_id}.md"))
            print(f"  ! previous journal ({old_id}) archived → "
                  f"{os.path.basename(target)} ({why})", flush=True)
        except OSError:
            pass
        return target

    def reconcile(self) -> list:
        """A step left `running` belongs to a process that is gone."""
        touched = []
        for st in self.data.get("steps", []):
            if st.get("state") == "running":
                st["state"] = "interrupted"
                st["note"] = (st.get("note", "") + " | interrupted by a crash").strip(" |")
                touched.append(st["id"])
        if touched:
            self.data["errors"].append(
                {"ts": now(), "class": "interrupted",
                 "detail": f"steps {touched} were in flight when the last run ended"})
            self.data["state"] = "running"
            self.save()
        return touched

    def save(self) -> None:
        self.data["updated"] = now()
        mkdirp(os.path.dirname(self.path) or ".")
        atomic_write_json(self.path, self.data)
        try:
            tmp = self.cfg.journal_md + ".tmp"
            with open(tmp, "w") as fh:
                fh.write(self.markdown())
            os.replace(tmp, self.cfg.journal_md)
        except OSError:
            pass

    def markdown(self) -> str:
        d = self.data
        b = d.get("budgets_used", {})
        out = [f"# agent journal — {d.get('task_id', '?')}", "",
               f"goal: {d.get('goal') or '(none)'}",
               f"state: **{d.get('state')}**  reason: `{d.get('reason') or '-'}`",
               f"started: {d.get('started')}  updated: {d.get('updated')}",
               f"budget: walls {b.get('walls', 0)} · rotations {b.get('rotations', 0)} · "
               f"resumes {b.get('resumes', 0)} · recycles {b.get('recycles', 0)} · "
               f"consecutive failures {b.get('consec_fail', 0)}", "", "## steps", ""]
        for st in d.get("steps", []):
            out.append(f"- [{'x' if st['state'] == 'done' else ('!' if st['state'] == 'failed' else ' ')}] "
                       f"**{st['id']}. {st['title']}** — state: {st['state']}, "
                       f"attempts: {st.get('attempts', 0)}"
                       + (f", note: {st['note']}" if st.get("note") else ""))
        if d.get("next_action"):
            out += ["", "## next action", "", d["next_action"]]
        if d.get("checkpoints"):
            out += ["", "## checkpoints", ""]
            for c in d["checkpoints"][-10:]:
                out.append(f"- {time.strftime('%H:%M:%S', time.localtime(c['ts']))} "
                           f"step {c.get('step')} → {c.get('commit', 'n/a')}")
        if d.get("errors"):
            out += ["", "## recent errors", ""]
            for e in d["errors"][-10:]:
                out.append(f"- [{e.get('class')}] {e.get('detail')}")
        return "\n".join(out) + "\n"

    # ---- queries / transitions -------------------------------------------
    def steps(self) -> list:
        return self.data.get("steps", [])

    def next_pending(self) -> "dict | None":
        for st in self.steps():
            if st.get("state") in ("pending", "interrupted"):
                return st
        return None

    def done_count(self) -> int:
        return sum(1 for st in self.steps() if st.get("state") == "done")

    def mark_running(self, step: dict) -> None:
        step["state"] = "running"
        step["started"] = now()
        step["attempts"] = int(step.get("attempts", 0)) + 1
        self.data["current_step"] = step["id"]
        self.data["next_action"] = step["title"]
        self.save()

    def mark_done(self, step: dict, note: str = "") -> None:
        step["state"] = "done"
        step["ended"] = now()
        if note:
            step["note"] = note
        self.data["current_step"] = 0
        self.data["next_action"] = ""
        self.save()

    def mark_failed(self, step: dict, note: str) -> None:
        step["state"] = "failed"
        step["ended"] = now()
        step["note"] = note
        self.data["errors"].append({"ts": now(), "class": "step-failed", "detail": note})
        self.save()

    def note_error(self, cls: str, detail: str) -> None:
        self.data.setdefault("errors", []).append(
            {"ts": now(), "class": cls, "detail": str(detail)[:500]})
        self.data["errors"] = self.data["errors"][-200:]
        self.save()

    def note_checkpoint(self, step_id: int, commit: str) -> None:
        self.data.setdefault("checkpoints", []).append(
            {"ts": now(), "step": step_id, "commit": commit})
        self.save()

    def finish(self, reason: str) -> None:
        self.data["state"] = "stopped" if reason not in ("done",) else "finished"
        self.data["reason"] = reason
        self.data["ended"] = now()
        self.save()


class Budget:
    """Counters with an honest exit.

    Rotation, wall and resume counts are unlimited by default (0 = no cap); the
    brakes that remain are the ones that must exist — a consecutive-failure
    limit and the wall-clock limit of the run.
    """

    def __init__(self, cfg: Config, journal: Journal, started: float = 0.0):
        self.cfg = cfg
        self.journal = journal
        self.started = started or float(journal.data.get("started") or now())
        self._mono_started = time.monotonic() - max(0, time.time() - self.started)
        used = journal.data.setdefault("budgets_used", {})
        for k in ("walls", "rotations", "resumes", "recycles", "stalls",
                  "consec_fail", "attempts", "transport_retries", "diagnostics",
                  "transport_primary_checks", "transport_rotations"):
            used.setdefault(k, 0)

    # ---- notes -----------------------------------------------------------
    def _bump(self, key: str, n: int = 1) -> int:
        used = self.journal.data.setdefault("budgets_used", {})
        used[key] = int(used.get(key, 0)) + n
        return used[key]

    def note_wall(self) -> int:
        return self._bump("walls")

    def note_rotations(self, n: int) -> int:
        return self._bump("rotations", max(0, n))

    def note_resume(self) -> int:
        return self._bump("resumes")

    def note_recycle(self) -> int:
        return self._bump("recycles")

    def note_stall(self) -> int:
        return self._bump("stalls")

    def note_attempt(self) -> int:
        return self._bump("attempts")

    def note_fail(self, transient: bool = True) -> int:
        return self._bump("consec_fail")

    def note_ok(self) -> None:
        self.journal.data["budgets_used"]["consec_fail"] = 0

    def used(self, key: str) -> int:
        return int(self.journal.data.get("budgets_used", {}).get(key, 0))

    def restart_clock(self) -> None:
        self.started = time.time()
        self._mono_started = time.monotonic()

    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self._mono_started)

    def remaining(self) -> float:
        return max(0.0, self.cfg.max_hours * 3600 - self.elapsed())

    def deadline(self) -> float:
        return self._mono_started + self.cfg.max_hours * 3600

    # ---- the only three ways a run ends by itself ------------------------
    def stop_reason(self) -> str:
        if self.elapsed() >= self.cfg.max_hours * 3600:
            return f"max-hours ({self.cfg.max_hours}h)"
        if self.used("consec_fail") >= self.cfg.max_consec_fail:
            return f"consecutive-failures ({self.cfg.max_consec_fail})"
        if self.cfg.max_walls and self.used("walls") >= self.cfg.max_walls:
            return f"max-walls ({self.cfg.max_walls})"
        if self.cfg.max_rotations and self.used("rotations") >= self.cfg.max_rotations:
            return f"max-rotations ({self.cfg.max_rotations})"
        if self.cfg.max_recycles and self.used("recycles") > self.cfg.max_recycles:
            return f"max-recycles ({self.cfg.max_recycles})"
        return ""

    def rate_backoff(self) -> int:
        """60 → 120 → 240 → 480 → 900 s, capped. Never a rotation."""
        seq = self.cfg.rate_backoff or [60]
        idx = min(max(0, self.used("consec_fail") - 1), len(seq) - 1)
        return int(seq[idx])


class RunStatus:
    """One small file a human (or a monitor) can read at any moment."""

    def __init__(self, cfg: Config, journal: Journal, budget: Budget):
        self.cfg = cfg
        self.journal = journal
        self.budget = budget
        self.state = "running"
        self.detail = ""

    def update(self, state: str = "", detail: str = "") -> None:
        if state:
            self.state = state
        if detail:
            self.detail = detail
        d = self.journal.data
        payload = {
            "version": VERSION, "task_id": d.get("task_id"), "state": self.state,
            "detail": self.detail, "started": int(self.budget.started),
            "elapsed_s": int(self.budget.elapsed()),
            "max_hours": self.cfg.max_hours,
            "walls": self.budget.used("walls"),
            "rotations": self.budget.used("rotations"),
            "resumes": self.budget.used("resumes"),
            "recycles": self.budget.used("recycles"),
            "stalls": self.budget.used("stalls"),
            "consec_fail": self.budget.used("consec_fail"),
            "transport_retries": self.budget.used("transport_retries"),
            "diagnostics": self.budget.used("diagnostics"),
            "transport_rotations": self.budget.used("transport_rotations"),
            "steps_done": self.journal.done_count(),
            "steps_total": len(self.journal.steps()),
            "last_error": (d.get("errors") or [{}])[-1].get("detail", ""),
            "updated": now(),
        }
        try:
            mkdirp(os.path.dirname(self.cfg.run_status_file) or ".")
            atomic_write_json(self.cfg.run_status_file, payload)
        except OSError:
            pass


# ---- guardrails ----------------------------------------------------------
FORBIDDEN_ACTIONS = [
    (r"\brm\s+-rf?\s+/(?:\s|$|\*)", "delete the filesystem root"),
    (r"~?/?\.ssh\b", "touch SSH keys"),
    (r"\b(?:force[- ]push|push\s+--force|push\s+-f)\b", "force-push a repository"),
    (r"\bfilter-branch\b|\bfilter-repo\b", "rewrite git history"),
    (r"/etc/hosts", "edit /etc/hosts"),
    (r"\bip6?tables\b|\bnft\b", "change the firewall"),
    (r"\bapt(?:-get)?\s+(?:remove|purge|autoremove)\b|\bdnf\s+remove\b",
     "remove system packages"),
    (r"\b(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:ba)?sh\b", "pipe a download into a shell"),
    (r"\bmkfs\b|\bdd\s+if=", "overwrite a device"),
    (r"\bsystemctl\s+(?:disable|mask)\s+opencode-unlimited", "disable the supervisor"),
]


def guardrail_preflight(cfg: Config, task_text: str) -> list:
    """Refuse, up front, a task that asks for something irreversible."""
    hits = []
    for pattern, why in FORBIDDEN_ACTIONS:
        m = re.search(pattern, task_text, re.IGNORECASE)
        if m:
            hits.append(f"{why} (matched: {m.group(0).strip()[:60]})")
    return hits


def _protected_paths(cfg: Config) -> list:
    home = os.path.expanduser("~")
    return [cfg.hosts_file, os.path.join(home, ".ssh"), os.path.join(home, ".gitconfig"),
            os.path.join(home, ".ssh", "authorized_keys"), cfg.config_file]


def _file_signature(path: str):
    """Content signature of a file. mtime is deliberately NOT part of it.

    2.4.1 compared (mtime, size). A live run then died with
    "guardrail violation: authorized_keys changed" although not a byte had
    changed: every external SSH login rewrites the file in place, which only
    bumps its mtime. Same size, same hash, dead run. Content is what matters.
    """
    try:
        with open(path, "rb") as fh:
            data = fh.read(8 * 1024 * 1024)
        return "file:%d:%s" % (len(data), hashlib.sha256(data).hexdigest())
    except OSError:
        return None


def _dir_signature(path: str):
    """Signature of a directory's entries: names and sizes, never mtimes.

    ``~/.ssh`` gets a new mtime whenever sshd touches anything inside it, and
    that is not the agent's doing, so mtime cannot be evidence here.
    """
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return None
    parts = []
    for name in names:
        try:
            parts.append("%s:%d" % (name, os.stat(os.path.join(path, name)).st_size))
        except OSError:
            parts.append("%s:?" % name)
    return "dir:%s" % hashlib.sha256("\n".join(parts).encode()).hexdigest()


def protected_snapshot(cfg: Config) -> dict:
    snap = {}
    for p in _protected_paths(cfg):
        snap[p] = _dir_signature(p) if os.path.isdir(p) else _file_signature(p)
    return snap


def audit_step(cfg: Config, before: dict) -> list:
    """Did this step touch something it had no business touching?"""
    after = protected_snapshot(cfg)
    return [f"{p} content changed" for p, v in after.items() if before.get(p, "missing") != v]


# ---- running one child with stall detection ------------------------------
def _process_table() -> dict:
    """Linux identities, not command-line substring matches or guessed PIDs."""
    result = {}
    try:
        names = os.listdir('/proc')
    except OSError:
        return result
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f'/proc/{name}/stat') as fh:
                fields = fh.read().rsplit(') ', 1)[1].split()
            result[int(name)] = (int(fields[1]), int(fields[2]), int(fields[19]), fields[0])
        except (OSError, IndexError, ValueError):
            pass
    return result


class OwnedProcessTree:
    """Remember descendants with start-time identities, including detached tools."""
    def __init__(self, proc):
        self.proc = proc
        self.identities = {}
        self.root_start = None
        self.collect()

    def collect(self):
        table = _process_table()
        root = table.get(self.proc.pid)
        if root and self.root_start is None:
            self.root_start = root[2]
            self.identities[self.proc.pid] = root[2]
        valid = {pid for pid, start in self.identities.items()
                 if pid in table and table[pid][2] == start}
        # The leader may already be reaped while an orphan retains its group.
        # Never adopt a reused root PID with a different start-time identity.
        group_owned = self.root_start is not None and (not root or root[2] == self.root_start)
        changed = True
        while changed:
            changed = False
            for pid, info in table.items():
                same_group = (group_owned and info[1] == self.proc.pid and info[2] >= self.root_start)
                if pid not in valid and (info[0] in valid or same_group):
                    self.identities[pid] = info[2]
                    valid.add(pid)
                    changed = True
        return table

    def active(self):
        table = self.collect()
        return {pid: table[pid] for pid, start in self.identities.items()
                if pid in table and table[pid][2] == start and table[pid][3] not in ('Z', 'X')}

    def stop(self, grace: float = 3.0) -> list:
        active = self.active()
        signalled = list(active)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            active = self.active()
            group = {pid for pid, info in active.items() if info[1] == self.proc.pid}
            if group:
                try:
                    os.killpg(self.proc.pid, sig)
                except ProcessLookupError:
                    pass
            for pid in active.keys() - group:
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
            end = time.monotonic() + (max(0, grace) if sig == signal.SIGTERM else 1)
            while time.monotonic() < end and self.active():
                self.proc.poll()
                time.sleep(.05)
            if not self.active():
                break
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        return signalled


def _emit_native(chunk: bytes, stderr: bool = False) -> None:
    dest = sys.stderr if stderr else sys.stdout
    try:
        if hasattr(dest, 'buffer'):
            dest.buffer.write(chunk)
            dest.buffer.flush()
        else:
            dest.write(chunk.decode('utf-8', 'replace'))
            dest.flush()
    except BrokenPipeError:
        raise KeyboardInterrupt


def run_child(cfg: Config, argv: list, env: dict, follower: "LogFollower",
              log: Log, cwd: "str | None" = None, *, deadline: "float | None" = None,
              on_tick=None, emit: bool = True, preexec_fn=None) -> dict:
    """Observe this invocation's native events, not server CPU or shared prose.

    The process gets a private session/process group. Cleanup begins only on
    cancellation/deadline/stall, or AFTER the native CLI exits. Pipe EOF is not
    the completion criterion: background tools may retain inherited stdout.
    """
    out = {"rc": 0, "chunk": b"", "stalled": False, "duration": 0.0,
           "deadline_expired": False, "failure": None, "session": "",
           "model": "", "text": "", "completed": False, "cleaned_pids": []}
    t0 = time.monotonic()
    cwd = os.path.realpath(cwd or os.getcwd())
    env = dict(env, PWD=cwd)
    structured = opencode_is_v2(cfg) and ("json" in argv or "--format=json" in argv)
    raw = bytearray()
    legacy = bytearray()
    events = NativeEvents()
    sel = selectors.DefaultSelector()
    proc = None
    tree = None
    last_change = t0
    last_tick = t0
    error_seen_at = None
    def consume(key):
        nonlocal last_change, error_seen_at
        try:
            chunk = os.read(key.fd, 65536)
        except BlockingIOError:
            return
        if not chunk:
            sel.unregister(key.fileobj)
            return
        if emit:
            _emit_native(chunk, stderr=key.data)
        if key.data:
            # Never interpret free-form stdout as a provider error. stderr has
            # contextual legacy errors only; v2 top-level events are stdout.
            if not structured:
                legacy.extend(chunk)
        else:
            raw.extend(chunk)
            if len(raw) > MAX_LOG_READ:
                del raw[:-MAX_LOG_READ]
            if structured:
                if events.feed(chunk):
                    last_change = time.monotonic()
                if events.failure and error_seen_at is None:
                    error_seen_at = time.monotonic()
            else:
                last_change = time.monotonic()
        if len(legacy) > MAX_LOG_READ:
            del legacy[:-MAX_LOG_READ]
    # A daemon has no terminal: its fd 0 may be closed outright. A child that
    # inherits that descriptor dies with "EBADF: bad file descriptor, read"
    # before it can send anything (opencode does read stdin), which used to
    # surface as an unverifiable rotation. Keep the terminal only when there
    # genuinely is one.
    try:
        mode = fcntl.fcntl(0, fcntl.F_GETFL) & os.O_ACCMODE
        stdin_usable = mode in (os.O_RDONLY, os.O_RDWR)
    except OSError:
        stdin_usable = False
    if structured or not stdin_usable:
        stdin_arg = subprocess.DEVNULL
    else:
        stdin_arg = None
    try:
        proc = subprocess.Popen(argv, env=env, cwd=cwd,
                                stdin=stdin_arg,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, preexec_fn=preexec_fn)
        tree = OwnedProcessTree(proc)
        for stream, is_err in ((proc.stdout, False), (proc.stderr, True)):
            os.set_blocking(stream.fileno(), False)
            sel.register(stream, selectors.EVENT_READ, is_err)
        while True:
            tree.collect()
            for key, _ in sel.select(.15):
                consume(key)
            if not structured:
                chunk = follower.poll()
                if chunk:
                    legacy.extend(chunk)
                    if len(legacy) > MAX_LOG_READ:
                        del legacy[:-MAX_LOG_READ]
                    last_change = time.monotonic()
            rc = proc.poll()
            if rc is not None:
                out['rc'] = rc
                # Only now may completed-call background tools be stopped.
                out['cleaned_pids'] = tree.stop(min(cfg.stall_kill_grace, 2))
                for _ in range(8):
                    ready = sel.select(0)
                    if not ready:
                        break
                    for key, _ in ready:
                        consume(key)
                break
            now_mono = time.monotonic()
            if error_seen_at is not None and now_mono-error_seen_at >= 1:
                # A terminal native ERROR is not a successful generating call.
                # Stop only this owned invocation, then let the recovery policy
                # retry it; do not cancel the entire managed task externally.
                out['cleaned_pids'] = tree.stop(cfg.stall_kill_grace)
                out['rc'] = proc.returncode if proc.returncode is not None else 1
                out['native_error_terminated'] = True
                break
            if on_tick and now_mono - last_tick >= 2:
                on_tick()
                last_tick = now_mono
            if deadline is not None and now_mono >= deadline:
                out['deadline_expired'] = True
                out['cleaned_pids'] = tree.stop(cfg.stall_kill_grace)
                out['rc'] = proc.returncode if proc.returncode is not None else -9
                break
            if cfg.stall_seconds and now_mono - last_change >= cfg.stall_seconds:
                out['stalled'] = True
                log(f'agent: no progress for {cfg.stall_seconds}s (native events) — stopping owned children', 'WARN')
                out['cleaned_pids'] = tree.stop(cfg.stall_kill_grace)
                out['rc'] = proc.returncode if proc.returncode is not None else -9
                break
        if structured:
            events.feed(b'', final=True)
            if out['rc'] == 0 and not events.completed and not events.failure and not out['stalled'] and not out['deadline_expired']:
                events.failure = _failure_record('native stream ended without a completed step')
            out.update(failure=events.failure, session=events.session,
                       model=events.model, text=events.text, completed=events.completed,
                       tool_events=events.tool_events)
        else:
            legacy.extend(follower.poll())
            failure = classify_failure(bytes(legacy))
            out.update(failure=failure,
                       session=(failure or {}).get('session', ''),
                       model=(failure or {}).get('model', ''),
                       text=bytes(raw).decode('utf-8', 'replace'))
        out['chunk'] = bytes(legacy)[-MAX_LOG_READ:]
    except OSError as exc:
        out.update(rc=126, chunk=str(exc).encode(), failure=_failure_record(str(exc)))
    finally:
        if tree:
            tree.stop(min(cfg.stall_kill_grace, 2))
        sel.close()
        if proc:
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()
        out['duration'] = time.monotonic() - t0
    return out


# ---- network patience ----------------------------------------------------
def wait_for_network(cfg: Config, log: Log, budget: Budget) -> bool:
    """Network down is a 'do nothing' event: no rotation, no spent block."""
    end = min(budget.deadline(), time.monotonic() + cfg.net_retry_window)
    while time.monotonic() < end:
        if ipv6_egress(cfg):
            log("agent: network is back")
            return True
        log(f"agent: network down — retrying in {cfg.net_retry_every}s "
            f"(no rotation)", "WARN")
        time.sleep(min(cfg.net_retry_every, max(0, end - time.monotonic())))
        budget.note_attempt()
    return bool(ipv6_egress(cfg))


# ---- git checkpoints -----------------------------------------------------
def git_checkpoint(cfg: Config, log: Log, journal: Journal, step_id: int) -> str:
    """Commit the work so a crash costs minutes, not the whole night."""
    root = cfg.agent_root
    if not shutil.which("git"):
        return ""
    try:
        probe = subprocess.run(["git", "-C", root, "rev-parse", "--is-inside-work-tree"],
                               capture_output=True, text=True, timeout=20)
    except Exception:
        return ""
    if probe.returncode != 0:
        log("agent: work dir is not a git repo — checkpoint skipped")
        return ""
    try:
        subprocess.run(["git", "-C", root, "add", "-A"], capture_output=True, timeout=60)
        diff = subprocess.run(["git", "-C", root, "diff", "--cached", "--quiet"])
        if diff.returncode == 0:
            return ""
        subprocess.run(["git", "-C", root, "-c", "user.name=opencode-unlimited",
                        "-c", "user.email=noreply@users.noreply.github.com",
                        "commit", "-qm", f"agent checkpoint: step {step_id} done"],
                       capture_output=True, timeout=60)
        sha = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        journal.note_checkpoint(step_id, sha)
        log(f"agent: checkpoint {sha} for step {step_id}")
        return sha
    except Exception as exc:
        log(f"agent: checkpoint failed: {exc}", "WARN")
        return ""


# ---- the agent loop ------------------------------------------------------
def _agent_lock(cfg: Config):
    mkdirp(os.path.dirname(cfg.agent_lock_file) or ".")
    try:
        fh = open(cfg.agent_lock_file, "a+")
    except OSError:
        return None
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"pid": os.getpid(), "ts": now()}))
        fh.flush()
    except OSError:
        pass
    return fh


def write_run_report(cfg: Config, journal: Journal, reason: str,
                     budget: "Budget | None" = None) -> str:
    d = journal.data
    b = d.get("budgets_used", {})
    path = os.path.join(os.path.dirname(cfg.journal_file) or ".",
                        f"run-report-{time.strftime('%Y%m%d-%H%M%S')}.md")
    done = [s for s in journal.steps() if s.get("state") == "done"]
    pending = [s for s in journal.steps() if s.get("state") in ("pending", "interrupted")]
    failed = [s for s in journal.steps() if s.get("state") == "failed"]
    lines = [f"# run report — {d.get('task_id', '?')}", "",
             f"- goal: {d.get('goal') or '(none)'}",
             f"- stopped because: **{reason}**",
             f"- elapsed: {int(b.get('seconds') or (budget.elapsed() if budget else 0))}s",
             f"- steps: {len(done)} done · {len(pending)} pending · {len(failed)} failed",
             f"- quota walls: {b.get('walls', 0)} · rotations: {b.get('rotations', 0)} · "
             f"resumes: {b.get('resumes', 0)} · recycles: {b.get('recycles', 0)} · "
             f"stalls: {b.get('stalls', 0)}",
             f"- transport retries: {b.get('transport_retries', 0)} · "
             f"secondary diagnoses: {b.get('diagnostics', 0)} · "
             f"transport rotation attempts: {b.get('transport_rotations', 0)}",
             "", "## finished", ""]
    lines += [f"- {s['id']}. {s['title']}" for s in done] or ["- (nothing)"]
    lines += ["", "## unfinished", ""]
    lines += [f"- {s['id']}. {s['title']} ({s['state']})" for s in pending] or ["- (nothing)"]
    if failed:
        lines += ["", "## failed", ""]
        lines += [f"- {s['id']}. {s['title']} — {s.get('note', '')}" for s in failed]
    if d.get("errors"):
        lines += ["", "## last errors", ""]
        lines += [f"- [{e.get('class')}] {e.get('detail')}" for e in d["errors"][-5:]]
    lines += ["", "## next action", "", d.get("next_action") or "(none)"]
    try:
        with open(path, "w") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        return ""
    return path


@managed_command
def cmd_agent(args, cfg: Config, log: Log) -> int:
    """Work through a task list for hours, on its own, and say what happened."""
    if not (cfg.oc_bin and os.access(cfg.oc_bin, os.X_OK)):
        print("  ✗ opencode binary not found (set OUC_OC_BIN)", file=sys.stderr)
        return 2
    if not require_state_write(cfg):
        return 1

    task_text = ""
    if getattr(args, "task", ""):
        try:
            with open(args.task) as fh:
                task_text = fh.read()
        except OSError as exc:
            print(f"  ✗ cannot read {args.task}: {exc}", file=sys.stderr)
            return 2
    task_text = task_text or " ".join(getattr(args, "args", []) or [])
    if not task_text.strip():
        print("  ✗ nothing to do: pass --task FILE or a task on the command line",
              file=sys.stderr)
        return 2

    if args.max_hours:
        cfg.max_hours = int(args.max_hours)
    if getattr(args, "model", ""):
        cfg.agent_model = args.model
    if getattr(args, "dir", ""):
        cfg.agent_root = os.path.abspath(args.dir)

    lock = _agent_lock(cfg)
    if lock is None:
        print(f"  ✗ another agent run holds {cfg.agent_lock_file} — refusing to "
              f"start a second one\n"
              f"    (delete that file only if you are sure no run is alive)",
              file=sys.stderr)
        return 1

    violations = guardrail_preflight(cfg, task_text)
    if violations:
        lock.close()
        print("  ✗ this task asks for something the agent must never do:",
              file=sys.stderr)
        for v in violations:
            print(f"      - {v}", file=sys.stderr)
        return 3

    journal = Journal(cfg)
    journal.open(task_text, goal=getattr(args, "goal", "") or "",
                 resume=not getattr(args, "fresh", False))
    mkdirp(cfg.agent_root)
    state = State(cfg)
    budget = Budget(cfg, journal)
    budget.restart_clock()
    journal.data["started"] = int(budget.started)
    journal.data["budgets_used"]["seconds"] = 0
    journal.data["state"] = "running"
    journal.save()
    status = RunStatus(cfg, journal, budget)
    status.update("running", "starting")
    follower = LogFollower(cfg, state)
    follower.skip_history()

    print(f"  ouc agent — {len(journal.steps())} step(s), limit "
          f"{cfg.max_hours}h, {budget.used('consec_fail')} consecutive failure(s) "
          f"so far", flush=True)
    print(f"  work dir: {cfg.agent_root}", flush=True)
    print("  guardrails on: force-push, /etc/hosts, firewall, SSH keys, "
          "package removal are refused", flush=True)

    reason = ""
    session_started = time.monotonic()
    session_turns = 0
    session_log_base = _log_size(cfg)
    step = journal.next_pending()
    while True:
        reason = budget.stop_reason()
        if reason:
            break
        step = journal.next_pending()
        if step is None:
            reason = ("done" if journal.done_count() == len(journal.steps())
                      else "incomplete")
            break
        if session_turns >= cfg.recycle_turns or \
                time.monotonic() - session_started >= cfg.recycle_hours * 3600 or \
                _log_size(cfg) - session_log_base >= cfg.recycle_log_bytes:
            journal.data["next_action"] = step["title"]
            journal.save()
            budget.note_recycle()
            session_started, session_turns = time.monotonic(), 0
            session_log_base = _log_size(cfg)
            log(f"agent: recycling the conversation "
                f"(recycle {budget.used('recycles')}) — a fresh session reads the journal")
            print(f"  ↺ fresh session (recycle {budget.used('recycles')}); "
                  f"the journal carries what matters", flush=True)

        ok, why = _run_one_step(cfg, log, state, journal, budget, status,
                                follower, step)
        session_turns += 1
        if not ok and why in ("fatal", "guardrail", "auth"):
            reason = why
            break
        if not ok and why == "no-block":
            reason = "no-working-block"
            break
        status.update("running", f"step {step['id']} {why or 'done'}")

    journal.data["budgets_used"]["seconds"] = int(budget.elapsed())
    journal.finish(reason)
    status.update("stopped", reason)
    report = write_run_report(cfg, journal, reason, budget)
    try:
        lock.close()
    except OSError:
        pass

    print("", flush=True)
    print(f"  stopped: {reason}", flush=True)
    print(f"  steps: {journal.done_count()}/{len(journal.steps())} done · "
          f"walls {budget.used('walls')} · rotations {budget.used('rotations')} · "
          f"resumes {budget.used('resumes')}", flush=True)
    if report:
        print(f"  report: {report}", flush=True)
    return 0 if reason == "done" else 1


def _log_size(cfg: Config) -> int:
    try:
        return os.stat(cfg.opencode_log).st_size
    except OSError:
        return 0


def _run_one_step(cfg: Config, log: Log, state: State, journal: Journal,
                  budget: Budget, status: RunStatus, follower: "LogFollower",
                  step: dict) -> tuple:
    """One native invocation at a time; all retry paths retain model and cwd."""
    journal.mark_running(step)
    before = protected_snapshot(cfg)
    attempts = int(step.get('attempts', 0))
    model = cfg.agent_model or step.get('model', '') or cfg.resume_model
    session = step.get('session', '')
    argv = opencode_run_argv(cfg, (["-m", model] if model else [])+[step['title']], auto=True)
    env = opencode_env(cfg, cfg.agent_root)
    original_argv = list(argv)
    transport = TransportRecovery(cfg, log, state, deadline=budget.deadline(),
        phase=f"agent-step-{step['id']}", budget=budget, journal=journal, status=status)
    while True:
        stop_reason = budget.stop_reason()
        if stop_reason:
            step['state'] = 'interrupted'
            journal.save()
            return False, stop_reason
        res = run_child(cfg, argv, env, follower, log, cwd=cfg.agent_root,
                        deadline=budget.deadline(),
                        on_tick=lambda: status.update('running', f"step {step['id']} in progress"))
        budget.note_attempt()
        kind = res.get('failure')
        if (kind or {}).get('class') != 'network':
            transport.reset_episode()
        session = res.get('session') or (kind or {}).get('session') or session
        model = model or res.get('model') or (kind or {}).get('model') or ''
        step.update(session=session, model=model, attempts=attempts)
        journal.save()
        violations = audit_step(cfg, before)
        if violations:
            detail = 'guardrail violation: ' + '; '.join(violations)
            journal.note_error('guardrail', detail)
            journal.mark_failed(step, detail)
            print(f'  ✗ {detail}', file=sys.stderr)
            return False, 'guardrail'
        if res.get('deadline_expired'):
            step['state'] = 'interrupted'
            step['note'] = 'run time budget expired during native call'
            journal.save()
            return False, budget.stop_reason() or 'max-hours'
        if res.get('stalled'):
            budget.note_stall()
            budget.note_fail()
            journal.note_error('stall', f'no native progress for {cfg.stall_seconds}s')
            status.update('running', 'stalled')
            if attempts >= 2:
                journal.mark_failed(step, 'stalled twice')
                return False, 'stall'
        elif kind is None and res['rc'] == 0:
            budget.note_ok()
            journal.mark_done(step)
            git_checkpoint(cfg, log, journal, step['id'])
            print(f"  ✓ step {step['id']} done ({int(res['duration'])}s)", flush=True)
            return True, ''
        elif kind is None or kind['class'] == 'unknown':
            budget.note_fail()
            detail = (kind or {}).get('hit') or f"opencode exited {res['rc']} with no known cause"
            journal.note_error('unknown', f'{detail} (attempt {attempts})')
            if attempts >= cfg.max_step_attempts:
                journal.mark_failed(step, f'unknown failure after {attempts} attempts')
                return False, 'exit'
        else:
            cls = kind['class']
            budget.note_fail()
            journal.note_error(cls, f"{kind['hit']} (attempt {attempts})")
            status.update('waiting', cls)
            log(f"agent: step {step['id']} hit a {cls} event ({kind['hit']})", 'WARN')
            if cls != 'fatal' and budget.stop_reason():
                step['state'] = 'interrupted'
                journal.save()
                return False, budget.stop_reason()
            if cls == 'fatal':
                journal.mark_failed(step, f"fatal: {kind['hit']}")
                print(f"  ✗ unrecoverable ({kind['hit']}) — stopping", file=sys.stderr)
                return False, 'fatal'
            if cls == 'quota':
                budget.note_wall()
                state.update(last_wall=now(), pending_wall=False)
                before_rot = int(state.load().get('hops') or 0)
                print('  … free limit reached: finding a block that really answers', flush=True)
                health = rotate_until_healthy(cfg, log, state,
                    deadline=min(budget.deadline(), time.monotonic()+max(60, cfg.resume_budget)), why='agent', model=model, cwd=cfg.agent_root)
                budget.note_rotations(int(state.load().get('hops') or 0)-before_rot)
                if not health.get('ok'):
                    journal.mark_failed(step, 'no working block')
                    return False, 'no-block'
                budget.note_resume()
                print(f"  ↻ continuing the same session on {health['block']} "
                      f"(wall {budget.used('walls')}, resume {budget.used('resumes')})", flush=True)
            elif cls == 'rate':
                wait = min(budget.rate_backoff(), budget.remaining())
                print(f'  … rate limited: waiting {int(wait)}s (no rotation, no new block)', flush=True)
                _sleep_quietly(log, wait, 'agent: rate limit')
            else:
                print('  … network problem: bounded same-model transport recovery', flush=True)
                if not transport.after_failure(model=model, cwd=cfg.agent_root):
                    why = transport.reason or 'network'
                    if budget.stop_reason():
                        step['state'] = 'interrupted'
                        journal.save()
                    else:
                        journal.mark_failed(step, f'transport recovery stopped: {why}')
                    return False, why
        attempts += 1
        argv = (resume_argv(cfg, session=session, model=model,
                           prompt=cfg.resume_prompt, auto=True,
                           exact=(kind or {}).get('class') == 'network')
                if session else list(original_argv))
        env = opencode_env(cfg, cfg.agent_root)


# ---- watchdog: restart the supervisor if it dies -------------------------
def cmd_watchdog(args, cfg: Config, log: Log) -> int:
    """Cron-friendly: bring the supervisor back if it is gone or silent.

    The supervisor cannot watch itself, so this is the piece that makes a
    portable install survive a crash, an OOM kill or a reboot without systemd.
    """
    wlog = Log(cfg.watchdog_log)
    hb = read_json(cfg.heartbeat, {}) or {}
    age = now() - int(hb.get("ts") or 0) if hb else 10 ** 9
    alive, pid, why = supervisor_running(cfg)
    if alive and age <= cfg.watchdog_stale:
        if getattr(args, "verbose", False):
            print(f"supervisor healthy (pid {pid}, heartbeat {age}s old)")
        return 0
    if alive:
        wlog(f"supervisor pid {pid} is alive but silent for {age}s — restarting",
             "WARN")
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        for _ in range(40):
            if not pid_alive(pid):
                break
            time.sleep(0.25)
    else:
        wlog(f"supervisor is not running ({why}) — starting it", "WARN")
    if cfg.mode == "systemd" and systemd_available() and not getattr(args, "portable", False):
        rc, out = systemctl("start", UNIT_NAME)
        wlog(f"systemctl start → {rc} {out.strip()[:120]}")
        return rc
    rc = daemonize(cfg, ["supervise"])
    wlog(f"portable start → {rc}")
    print(f"supervisor restarted (rc={rc})")
    return rc



def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ouc", description=f"{BRAND} {VERSION} controller")
    p.add_argument("--version", action="version", version=f"{VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        s = sub.add_parser(name, help=help_)
        s.set_defaults(func=fn)
        return s

    s = add("install", cmd_install, "install the unit/supervisor")
    s.add_argument("--portable", action="store_true", help="force portable mode")
    s.add_argument("--proxy", action="store_true",
                   help="proxy mode: no TUN, no firewall (Codespaces/Docker/CI)")
    s.add_argument("--assume-root", action="store_true")

    s = add("uninstall", cmd_uninstall, "remove everything (incl. legacy leftovers)")
    s.add_argument("--assume-root", action="store_true")
    s.add_argument("--keep-state", action="store_true")

    s = add("start", cmd_start, "start the supervisor")
    s.add_argument("--portable", action="store_true")
    s.add_argument("--if-dead", action="store_true",
                   help="do nothing if a healthy supervisor is already running "
                        "(safe for cron/watchdog)")
    add("stop", cmd_stop, "stop the supervisor and remove the kill-switch")

    s = add("status", cmd_status, "show status")
    s.add_argument("--json", action="store_true")

    s = add("supervise", cmd_supervise, "run the supervisor loop")
    s.add_argument("--foreground", action="store_true")

    s = add("hop", cmd_hop, "rotate to a fresh IPv6 /64 now")
    s.add_argument("--wait", type=int, default=90)
    s.add_argument("--backend", default="", choices=["", *BACKENDS],
                   help="force one backend for this rotation "
                        "(default: the configured ladder)")

    add("repair", cmd_repair, "repair the tunnel and re-arm the firewall")
    add("rescue", cmd_rescue, "force a working network, whatever the state")
    s = add("pin", cmd_pin, "pin opencode's hosts to the tunnel's IPv6 (on|off|status)")
    s.add_argument("action", nargs="?", default="status", choices=["on", "off", "status"])
    s = add("verify", cmd_verify, "make one real request and report availability for the selected model")
    s.add_argument("-m", "--model", default="", help="model to verify (default: configured test model)")
    s = add("bridge", cmd_bridge, "run the HTTP->SOCKS5 bridge for proxy mode")
    s.add_argument("--listen", default="")
    s.add_argument("--socks", default="")
    s.add_argument("--dynamic", action="store_true",
                   help="follow state.json active_socks_port (WARP, Psiphon or "
                        "Riseup) so a mid-task fallback needs no environment change")
    s = add("riseup-socks", cmd_riseup_socks,
            "run the SOCKS5 relay whose sockets are bound to the Riseup tun")
    s.add_argument("--listen", default="")
    s.add_argument("--iface", default="")
    s.add_argument("--tun-ip", default="")
    s.add_argument("--dns", default="")
    s.add_argument("--allow-unbound", action="store_true",
                   help="do not require SO_BINDTODEVICE (tests only)")
    add("doctor", cmd_doctor, "health check")
    add("config", cmd_config, "print effective configuration")

    s = add("killswitch", cmd_killswitch, "on|off|status")
    s.add_argument("action", choices=["on", "off", "status"])

    s = add("scan-once", cmd_scan_once, "one quota-detection pass")
    s.add_argument("--no-rotate", action="store_true")

    s = add("lane", cmd_lane, "launch opencode with the IPv6 pin")
    s.add_argument("args", nargs=argparse.REMAINDER)

    s = add("run", cmd_run,
            "run opencode; on a free-limit wall, wait for a working WARP block "
            "and continue the same session")
    s.add_argument("args", nargs=argparse.REMAINDER)
    s = add("agent", cmd_agent,
            "work through a task list for hours: journal, guardrails, budgets, "
            "stall detection, honest stop and a report")
    s.add_argument("--task", default="", help="file with one step per line (- or 1.)")
    s.add_argument("--dir", default="", help="work directory (default: current)")
    s.add_argument("--goal", default="", help="one line describing the goal")
    s.add_argument("-m", "--model", default="",
                   help="model for every step (e.g. opencode/deepseek-v4.1-flash-free)")
    s.add_argument("--max-hours", type=int, default=0,
                   help="override OUC_MAX_HOURS (default 10)")
    s.add_argument("--fresh", action="store_true", help="ignore an existing journal")
    s.add_argument("args", nargs=argparse.REMAINDER)

    s = add("watchdog", cmd_watchdog,
            "cron-friendly: restart the supervisor if it died or went silent")
    s.add_argument("--portable", action="store_true")
    s.add_argument("--verbose", action="store_true")

    s = add("resume", cmd_resume,
            "continue the last (or --session) opencode session on a working block")
    s.add_argument("-s", "--session", default="", help="session id (ses_…)")
    s.add_argument("-m", "--model", default="", help="model, default: the one that was interrupted")
    s.add_argument("-p", "--prompt", default="", help="continuation prompt")
    s.add_argument("--reason", default="manual", help=argparse.SUPPRESS)
    return p


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "args", None) is not None and args.cmd == "lane":
        pass
    cfg = Config()
    log = Log(os.path.join(cfg.state_dir, "ouc.log"))
    try:
        if args.cmd == "lane":
            return cmd_lane(args.args, cfg, log)
        if args.cmd == "stop":
            return cmd_stop(argparse.Namespace(portable=False), cfg, log)
        if args.cmd == "start":
            return cmd_start(args, cfg, log)
        return args.func(args, cfg, log)
    except KeyboardInterrupt:
        return 130
    except StateLockError as exc:
        print(f"  ✗ {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"  ✗ configuration/argument error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
