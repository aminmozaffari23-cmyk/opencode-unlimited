#!/usr/bin/env python3
"""Offline coverage for the Riseup third backend.

Four layers, all local:
  * provider-document parsing and OpenVPN config generation (no processes),
  * the real SOCKS5 relay with device binding disabled (no TUN, no network),
  * full `ouc hop --backend riseup` rotations against a fake openvpn, a fake
    relay and the backend-aware egress probe,
  * proxy-mode lifecycle and full hops against a fake userspace helper (no
    root, no TUN, no openvpn, no relay), including a portable user-level
    supervisor started without sudo.

The CLI layer proves the parts that cannot be unit-tested honestly: gateway
cycling, state/route_generation updates, tunnel teardown on stop/failure, the
Psiphon-to-Riseup handover, and that a rotation holds its lease under
contention. Nothing here contacts Riseup or opens a real tunnel.
"""
import importlib.util
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "tests" / "helpers"
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(HELPER))
from pingpong_fixture import Fixture, free_port  # noqa: E402


def _test_uid() -> int:
    """The ordinary user that owns the checkout (1000 in Codespaces)."""
    return os.stat(ROOT).st_uid or 1000


def _drop_to_test_uid() -> None:
    """Become the ordinary checkout owner so a root run still tests no-root.

    The proxy-mode contract is that the helper needs no root. Running the CLI
    directly as root would prove nothing, so when the suite itself is root the
    child is demoted to the checkout owner and the fixture tree is made
    writable first.
    """
    uid = _test_uid()
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)


SPEC = importlib.util.spec_from_file_location("ouc_riseup_under_test",
                                              ROOT / "ouc.py")
ouc = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ouc
SPEC.loader.exec_module(ouc)


def write_riseup_documents(root: Path) -> dict:
    eip = {"gateways": [
        {"host": "vpn01.riseup.test", "ip_address": "203.0.113.11",
         "location": "Paris", "capabilities": {"transport": [
            {"type": "openvpn", "protocols": ["tcp"], "ports": ["80", "443"]}]}},
        {"host": "vpn02.riseup.test", "ip_address": "203.0.113.12",
         "location": "Amsterdam", "capabilities": {"transport": [
            {"type": "openvpn", "protocols": ["udp", "tcp"],
             "ports": ["1194", "53"]}]}},
        {"host": "vpn03.riseup.test", "ip_address": "203.0.113.13",
         "location": "Montreal", "capabilities": {"transport": [
            {"type": "openvpn", "protocols": ["tcp"], "ports": ["443"]}]}},
        {"host": "vpn04.riseup.test", "ip_address": "203.0.113.14",
         "location": "Seattle", "capabilities": {"transport": [
            {"type": "openvpn", "protocols": ["udp"], "ports": ["1194"]}]}},
    ]}
    (root / "riseup-eip.json").write_text(json.dumps(eip))
    (root / "riseup-cert.pem").write_text(
        "-----BEGIN CERTIFICATE-----\nZmFrZS1yaXNldXAtY2VydA==\n"
        "-----END CERTIFICATE-----\n"
        "-----BEGIN RSA PRIVATE KEY-----\nZmFrZS1yaXNldXAta2V5\n"
        "-----END RSA PRIVATE KEY-----\n")
    (root / "riseup-ca.crt").write_text(
        "-----BEGIN CERTIFICATE-----\nZmFrZS1yaXNldXAtY2E=\n"
        "-----END CERTIFICATE-----\n")
    (root / "riseup.json").write_text(json.dumps({
        "by_gateway": {"vpn01.riseup.test": "203.0.113.101",
                       "vpn02.riseup.test": "203.0.113.102",
                       "vpn03.riseup.test": "203.0.113.103",
                       "vpn04.riseup.test": "203.0.113.104"},
        "ips": ["203.0.113.101", "203.0.113.102", "203.0.113.103",
                "203.0.113.104"], "index": 0}))
    return eip


class RiseupFixture(Fixture):
    """The standard ping-pong sandbox with the Riseup fakes wired in."""

    def __init__(self, extra_env=None):
        self.extra_env = dict(extra_env or {})

    def __enter__(self):
        super().__enter__()
        self.riseup_port = free_port()
        self.riseup_http_port = free_port()
        write_riseup_documents(self.root)
        self.env.update({
            "OUC_RISEUP_BIN": str(HELPER / "fake_openvpn.py"),
            "OUC_RISEUP_SOCKS_BIN": str(HELPER / "fake_riseup_relay.py"),
            "OUC_RISEUP_MODE": "tun",
            "FAKE_OPENVPN_LOG": str(self.root / "openvpn.log"),
            "FAKE_RISEUP_RELAY_LOG": str(self.root / "riseup-relay.log"),
            "FAKE_RISEUP_PROXY_LOG": str(self.root / "riseup-proxy.log"),
            "FAKE_RISEUP_STATE": str(self.root / "riseup.json"),
            "OUC_RISEUP_EIP_FILE": str(self.root / "riseup-eip.json"),
            "OUC_RISEUP_CERT_FILE": str(self.root / "riseup-cert.pem"),
            "OUC_RISEUP_CA_FILE": str(self.root / "riseup-ca.crt"),
            "OUC_RISEUP_IFACE": "ouc-riseup",
            "OUC_RISEUP_TUN_IP": "10.41.0.14",
            "OUC_RISEUP_SKIP_TUN_CHECK": "1",
            "OUC_RISEUP_START_WAIT": "5",
            "OUC_RISEUP_SOCKS_HOST": "127.0.0.1",
            "OUC_RISEUP_SOCKS_PORT": str(self.riseup_port),
            "OUC_RISEUP_HTTP_PORT": str(self.riseup_http_port),
            # sandbox_scope.main() also checks the install paths, not just the
            # state paths. Keep every one of them inside the fixture root.
            "OUC_UNIT_DIR": str(self.root / "systemd"),
            "OUC_BIN_PATH": str(self.root / "bin" / "ouc"),
            "OUC_LIB_DIR": str(self.root / "lib"),
        })
        self.env.update(self.extra_env)
        check = subprocess.run(
            [sys.executable, str(HELPER / "sandbox_scope.py"),
             str(ROOT / "ouc.py"), str(self.root)],
            env=self.env, capture_output=True, text=True)
        if check.returncode != 0:
            raise RuntimeError(check.stdout + check.stderr)
        return self

    def openvpn_starts(self):
        return read_jsonl(self.root / "openvpn.log")

    def relay_starts(self):
        return read_jsonl(self.root / "riseup-relay.log")

    def proxy_starts(self):
        return read_jsonl(self.root / "riseup-proxy.log")

    def command_as_user(self, *args, timeout=120):
        """Run the controller with no sudo, demoting if the suite is root."""
        kwargs = dict(cwd=ROOT, env=dict(self.env), capture_output=True,
                      text=True, timeout=timeout)
        if os.geteuid() == 0:
            subprocess.run(["chmod", "-R", "a+rwX", str(self.root)], check=True)
            kwargs["preexec_fn"] = _drop_to_test_uid
        return subprocess.run([sys.executable, str(ROOT / "ouc.py"), *args],
                              **kwargs)

    def pidfile(self, name):
        try:
            return int((self.state / "riseup" / name).read_text().split()[0])
        except (OSError, ValueError):
            return 0


def read_jsonl(path: Path) -> list:
    try:
        return [json.loads(line) for line in path.read_text().splitlines()
                if line.strip()]
    except OSError:
        return []


def alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(") ", 1)[1].split()[0] not in ("Z", "X")
    except (OSError, IndexError):
        return False


def wait_gone(pid: int, timeout: float = 6.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.1)
    return not alive(pid)


def wait_cmdline(pid: int, needle: str, timeout: float = 6.0) -> bool:
    """Wait for a just-spawned child to finish exec'ing.

    Between fork and exec /proc/<pid>/cmdline still shows the parent, so a
    test that inspects ownership immediately is racing the scheduler. That
    race made this suite fail once on a fresh Codespace and pass locally.
    """
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            cmd = (Path(f"/proc/{pid}/cmdline").read_bytes()
                   .replace(b"\0", b" ").decode(errors="replace"))
        except OSError:
            cmd = ""
        if needle in cmd:
            return True
        time.sleep(0.05)
    return False


def cfg_namespace(root: Path) -> SimpleNamespace:
    riseup_dir = root / "state" / "riseup"
    return SimpleNamespace(
        riseup_bin=str(HELPER / "fake_openvpn.py"),
        riseup_mode="tun",
        riseup_mode_error="",
        riseup_proxy_bin="",
        riseup_tls_server_name="",
        riseup_dir=str(riseup_dir),
        riseup_config=str(riseup_dir / "openvpn.conf"),
        riseup_ca=str(riseup_dir / "ca.crt"),
        riseup_cert=str(riseup_dir / "cert.pem"),
        riseup_eip_cache=str(riseup_dir / "eip-service.json"),
        riseup_pid_file=str(riseup_dir / "openvpn.pid"),
        riseup_log=str(riseup_dir / "openvpn.log"),
        riseup_relay_pid_file=str(riseup_dir / "relay.pid"),
        riseup_relay_log=str(riseup_dir / "relay.log"),
        riseup_iface="ouc-riseup",
        riseup_socks_host="127.0.0.1",
        riseup_socks_port=19070,
        riseup_http_port=19071,
        riseup_start_wait=5,
        riseup_eip_url="https://example.invalid/eip",
        riseup_cert_url="https://example.invalid/cert",
        riseup_ca_url="https://example.invalid/ca",
        riseup_eip_file=str(root / "riseup-eip.json"),
        riseup_cert_file="",
        riseup_ca_file="",
        riseup_gateway="",
        riseup_region="",
        riseup_socks_bin="",
        riseup_tun_ip="10.41.0.14",
        riseup_skip_tun_check=True,
        riseup_dns="10.41.0.1",
        riseup_refresh=86400,
    )


class RiseupDocuments(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ouc-riseup-unit.")
        self.root = Path(self.tmp.name)
        self.cfg = cfg_namespace(self.root)
        self.rs = ouc.Riseup(self.cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gateway_order_and_port_preference(self):
        self.rs._eip = write_riseup_documents(self.root)
        gateways = self.rs.gateways()
        self.assertEqual([g["host"] for g in gateways],
                         ["vpn01.riseup.test", "vpn02.riseup.test",
                          "vpn03.riseup.test", "vpn04.riseup.test"])
        self.assertEqual(gateways[0]["port"], "443")
        self.assertEqual(gateways[1]["port"], "1194")
        self.assertEqual(gateways[2]["port"], "443")
        self.assertEqual(gateways[3]["port"], "1194")
        self.assertEqual([g["proto"] for g in gateways],
                         ["tcp4", "tcp4", "tcp4", "udp4"])
        self.assertEqual(gateways[0]["location"], "Paris")

    def test_gateway_filters_by_host_and_region(self):
        self.rs._eip = {"gateways": write_riseup_documents(self.root)["gateways"]}
        self.cfg.riseup_region = "amsterdam"
        self.assertEqual([g["host"] for g in self.rs.gateways()],
                         ["vpn02.riseup.test"])
        self.cfg.riseup_region = ""
        self.cfg.riseup_gateway = "203.0.113.13"
        self.assertEqual([g["host"] for g in self.rs.gateways()],
                         ["vpn03.riseup.test"])

    def test_config_text_is_route_nopull_and_uses_the_bundle(self):
        gw = {"host": "vpn01.riseup.test", "ip": "203.0.113.11",
              "port": "443", "proto": "tcp4"}
        text = self.rs.config_text(gw)
        for line in ("dev ouc-riseup", "dev-type tun", "proto tcp4",
                     "remote 203.0.113.11 443", "nobind", "persist-key",
                     "persist-tun", "remote-cert-tls server", "auth SHA512",
                     "cipher AES-256-GCM", "data-ciphers AES-256-GCM",
                     "tls-version-min 1.2", "route-nopull",
                     "ping-restart 60"):
            self.assertIn(line, text)
        self.assertIn(f"ca {self.cfg.riseup_ca}", text)
        self.assertIn(f"cert {self.cfg.riseup_cert}", text)
        self.assertIn(f"key {self.cfg.riseup_cert}", text)

    def test_prepare_rejects_a_non_certificate_ca(self):
        self.cfg.riseup_ca_file = str(self.root / "bad-ca")
        (self.root / "bad-ca").write_text("not a certificate")
        write_riseup_documents(self.root)
        self.cfg.riseup_cert_file = str(self.root / "riseup-cert.pem")
        ok, detail = self.rs.prepare(allow_fetch=False)
        self.assertFalse(ok)
        self.assertIn("CA", detail)

    def test_prepare_rejects_a_cert_without_a_private_key(self):
        write_riseup_documents(self.root)
        self.cfg.riseup_ca_file = str(self.root / "riseup-ca.crt")
        cert = self.root / "cert-no-key"
        cert.write_text("-----BEGIN CERTIFICATE-----\nZmFrZQ==\n"
                        "-----END CERTIFICATE-----\n")
        self.cfg.riseup_cert_file = str(cert)
        ok, detail = self.rs.prepare(allow_fetch=False)
        self.assertFalse(ok)
        self.assertIn("private key", detail)

    def test_prepare_writes_the_private_bundle_0600(self):
        write_riseup_documents(self.root)
        self.cfg.riseup_ca_file = str(self.root / "riseup-ca.crt")
        self.cfg.riseup_cert_file = str(self.root / "riseup-cert.pem")
        ok, detail = self.rs.prepare(allow_fetch=False)
        self.assertTrue(ok, detail)
        self.assertEqual(os.stat(self.cfg.riseup_cert).st_mode & 0o777, 0o600)
        self.assertIn(b"PRIVATE KEY",
                      Path(self.cfg.riseup_cert).read_bytes())

    def test_proxy_mode_requires_a_helper_not_openvpn(self):
        self.cfg.riseup_mode = "proxy"
        self.cfg.riseup_bin = str(self.root / "missing-openvpn")
        self.cfg.riseup_proxy_bin = ""
        ok, detail = self.rs.available()
        self.assertFalse(ok)
        self.assertIn("OUC_RISEUP_PROXY_BIN", detail)

    def test_proxy_mode_accepts_a_helper_without_openvpn(self):
        helper = HELPER / "fake_riseup_proxy.py"
        self.cfg.riseup_mode = "proxy"
        self.cfg.riseup_bin = str(self.root / "missing-openvpn")
        self.cfg.riseup_proxy_bin = str(helper)
        ok, detail = self.rs.available()
        self.assertTrue(ok, detail)
        self.assertEqual(detail, str(helper))

    def test_builtin_helper_check_is_cached_and_initialized(self):
        # The bundled launcher is checked once per mtime; constructing a fresh
        # Riseup and calling available() twice must not trip over a cache
        # attribute that belongs to the Riseup object, not Config.
        helper = self.root / "ouc-riseup-proxy"
        helper.write_text("#!/bin/sh\nexit 0\n")
        helper.chmod(0o755)
        self.cfg.riseup_mode = "proxy"
        self.cfg.riseup_proxy_bin = str(helper)
        for _ in range(2):
            ok, detail = self.rs.available()
            self.assertTrue(ok, detail)
            self.assertEqual(detail, str(helper))

    def test_status_reports_the_derived_tls_name(self):
        helper = self.root / "ouc-riseup-proxy"
        helper.write_text("#!/bin/sh\nexit 0\n")
        helper.chmod(0o755)
        self.cfg.riseup_mode = "proxy"
        self.cfg.riseup_proxy_bin = str(helper)
        self.cfg.riseup_gateway = "vpn02-par.riseup.net"
        self.assertEqual(self.rs.status()["tls_server_name"], "vpn02-par")

    def test_unknown_mode_fails_closed(self):
        self.cfg.riseup_mode = "proxyy"
        self.cfg.riseup_mode_error = (
            "unknown OUC_RISEUP_MODE='proxyy'; expected 'tun' or 'proxy'")
        ok, detail = self.rs.available()
        self.assertFalse(ok)
        self.assertIn("unknown OUC_RISEUP_MODE", detail)

    def test_userspace_config_has_no_host_mode_directives(self):
        gw = {"host": "vpn01.riseup.test", "ip": "203.0.113.11",
              "port": "1194", "proto": "udp4"}
        text = self.rs.config_text(gw, userspace=True)
        for line in ("dev tun", "dev-type tun", "proto udp4",
                     "remote 203.0.113.11 1194", "remote-cert-tls server",
                     "cipher AES-256-GCM", "data-ciphers AES-256-GCM"):
            self.assertIn(line, text)
        for absent in ("dev ouc-riseup", "route-nopull", "persist-tun",
                       "persist-key"):
            self.assertNotIn(absent, text)
        # The gateway certificate is issued for the short node name; the
        # helper must verify exactly that name, not fall back to unverified TLS.
        self.assertIn("# ouc-tls-server-name vpn01", text)
        self.assertIn(f"ca {self.cfg.riseup_ca}", text)
        self.assertIn(f"cert {self.cfg.riseup_cert}", text)
        self.assertIn(f"key {self.cfg.riseup_cert}", text)

    def test_userspace_tls_name_override_and_short_gateway_name(self):
        gw = {"host": "vpn02-par.riseup.net", "ip": "203.0.113.12",
              "port": "1194", "proto": "udp4"}
        self.assertIn("# ouc-tls-server-name vpn02-par",
                      self.rs.config_text(gw, userspace=True))
        self.cfg.riseup_tls_server_name = "vpn02-par.example"
        self.assertIn("# ouc-tls-server-name vpn02-par.example",
                      self.rs.config_text(gw, userspace=True))
        # TUN mode uses OpenVPN's own verification and must not gain the hint.
        self.assertNotIn("ouc-tls-server-name",
                         self.rs.config_text(gw, userspace=False))


class RiseupProxyLifecycle(unittest.TestCase):
    """The proxy engine is a foreground helper; no TUN and no root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ouc-riseup-proxy.")
        self.root = Path(self.tmp.name)
        self.cfg = cfg_namespace(self.root)
        write_riseup_documents(self.root)
        self.cfg.riseup_mode = "proxy"
        self.cfg.riseup_proxy_bin = str(HELPER / "fake_riseup_proxy.py")
        self.cfg.riseup_socks_port = free_port()
        self.cfg.riseup_tun_ip = ""
        self.cfg.riseup_skip_tun_check = False
        self._saved = {k: os.environ.get(k) for k in
                       ("OUC_TEST_SANDBOX", "FAKE_RISEUP_PROXY_LOG")}
        os.environ["OUC_TEST_SANDBOX"] = str(self.root)
        os.environ["FAKE_RISEUP_PROXY_LOG"] = str(self.root / "proxy.log")
        self.rs = ouc.Riseup(self.cfg)

    def tearDown(self):
        try:
            self.rs.stop()
        except Exception:
            pass
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def test_start_opens_socks_without_root_or_tun(self):
        gw = {"host": "vpn01.riseup.test", "ip": "203.0.113.11",
              "port": "1194", "proto": "udp4"}
        with mock.patch.object(os, "geteuid", return_value=1000):
            ok, detail = self.rs.start(gw, wait=5)
        self.assertTrue(ok, detail)
        self.assertTrue(self.rs.connected())
        self.assertGreater(self.rs.pid(), 0)
        ok, detail = self.rs.ensure_relay()
        self.assertTrue(ok, detail)
        text = Path(self.cfg.riseup_config).read_text()
        self.assertIn("dev tun", text)
        self.assertNotIn("route-nopull", text)
        starts = [e for e in read_jsonl(self.root / "proxy.log")
                  if e.get("event") == "start"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["listen"],
                         f"127.0.0.1:{self.cfg.riseup_socks_port}")
        self.assertEqual(starts[0]["dns"], "10.41.0.1")
        self.assertIn("dev tun", starts[0]["config_body"])
        self.assertEqual(starts[0]["proxy_env"], {})
        self.rs.stop()
        self.assertFalse(self.rs.connected())

    def test_pid_and_orphan_cleanup_accept_the_supervisor_and_child(self):
        """The pidfile names the supervisor; the child carries the config."""
        generated = self.cfg.riseup_config + ".singbox.json"
        Path(generated).parent.mkdir(parents=True, exist_ok=True)
        Path(generated).write_text("{}\n")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        helper = bin_dir / "ouc-riseup-proxy"
        helper.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n")
        helper.chmod(0o755)
        fake = bin_dir / "sing-box"
        fake.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n")
        fake.chmod(0o755)
        self.cfg.riseup_proxy_bin = str(helper)
        proc = subprocess.Popen([str(helper), "--config", self.cfg.riseup_config,
                                 "--listen", "127.0.0.1:0"])
        proc2 = subprocess.Popen([str(fake), "run", "-c", generated])
        try:
            Path(self.cfg.riseup_pid_file).write_text(f"{proc.pid}\n")
            self.assertEqual(self.rs.pid(), proc.pid)
            self.assertTrue(wait_cmdline(proc2.pid, generated))
            self.assertIn(proc2.pid, self.rs._orphan_pids())
            # A sing-box using a different profile is not ours.
            other = self.root / "other.conf.singbox.json"
            other.write_text("{}\n")
            proc3 = subprocess.Popen([str(fake), "run", "-c", str(other)])
            try:
                self.assertTrue(wait_cmdline(proc3.pid, str(other)))
                self.assertNotIn(proc3.pid, self.rs._orphan_pids())
            finally:
                proc3.terminate()
                proc3.wait(timeout=5)
        finally:
            proc2.terminate()
            proc2.wait(timeout=5)
            proc.terminate()
            proc.wait(timeout=5)

    def test_ensure_relay_trusts_the_supervised_singbox_child(self):
        """The listener is owned by sing-box, a child of the pidfile helper."""
        generated = self.cfg.riseup_config + ".singbox.json"
        Path(generated).parent.mkdir(parents=True, exist_ok=True)
        Path(generated).write_text("{}\n")
        Path(generated + ".ready").write_text("0 0\n")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        helper = bin_dir / "ouc-riseup-proxy"
        helper.write_text(
            "#!/usr/bin/env python3\n"
            "import signal, subprocess, sys, time\n"
            "listen = sys.argv[sys.argv.index('--listen') + 1]\n"
            "port = int(listen.rsplit(':', 1)[1])\n"
            "code = ('import socket,time\\n'\n"
            "        's=socket.socket()\\n'\n"
            "        's.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)\\n'\n"
            "        's.bind((\"127.0.0.1\",%d))\\n'\n"
            "        's.listen(4)\\n'\n"
            "        'time.sleep(30)\\n') % port\n"
            "child = subprocess.Popen([sys.executable, '-c', code])\n"
            "def stop(*_):\n"
            "    child.terminate(); child.wait(); sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "time.sleep(30)\n")
        helper.chmod(0o755)
        self.cfg.riseup_proxy_bin = str(helper)
        proc = subprocess.Popen(
            [str(helper), "--config", self.cfg.riseup_config,
             "--listen", f"127.0.0.1:{self.cfg.riseup_socks_port}"])
        try:
            for _ in range(80):
                if ouc.port_open("127.0.0.1", self.cfg.riseup_socks_port):
                    break
                time.sleep(0.05)
            else:
                self.fail("the fake sing-box child did not listen")
            Path(self.cfg.riseup_pid_file).write_text(f"{proc.pid}\n")
            ok, detail = self.rs.ensure_relay()
            self.assertTrue(ok, detail)
            self.assertEqual(self.rs.pid(), proc.pid)
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class RiseupRelay(unittest.TestCase):
    def test_socks5_relay_forwards_without_a_tun(self):
        echo = socket.socket()
        echo.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        echo.bind(("127.0.0.1", 0))
        echo.listen(4)
        echo_port = echo.getsockname()[1]
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    conn, _ = echo.accept()
                except OSError:
                    return
                def pump(c=conn):
                    try:
                        while True:
                            data = c.recv(4096)
                            if not data:
                                break
                            c.sendall(data)
                    except OSError:
                        pass
                    finally:
                        c.close()
                threading.Thread(target=pump, daemon=True).start()

        threading.Thread(target=serve, daemon=True).start()
        relay_port = free_port()
        relay_root = Path(tempfile.mkdtemp(prefix="ouc-relay."))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("OUC_", "FAKE_"))}
        env.update(OUC_STATE_DIR=str(relay_root), OUC_RISEUP_TUN_IP="")
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "ouc.py"), "riseup-socks",
             "--allow-unbound", "--listen", f"127.0.0.1:{relay_port}",
             "--iface", "lo", "--tun-ip", "0.0.0.0", "--dns", "127.0.0.1"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            for _ in range(80):
                try:
                    with socket.create_connection(("127.0.0.1", relay_port),
                                                  timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                self.fail("riseup-socks did not listen")
            sock = socket.create_connection(("127.0.0.1", relay_port), timeout=5)
            try:
                sock.sendall(b"\x05\x01\x00")
                self.assertEqual(sock.recv(2), b"\x05\x00")
                sock.sendall(b"\x05\x01\x00\x01"
                             + socket.inet_aton("127.0.0.1")
                             + struct.pack("!H", echo_port))
                reply = sock.recv(10)
                self.assertEqual(reply[:2], b"\x05\x00", reply)
                sock.sendall(b"through-the-relay\n")
                self.assertEqual(sock.recv(64), b"through-the-relay\n")
            finally:
                sock.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            stop.set()
            echo.close()
            shutil.rmtree(relay_root, ignore_errors=True)

    def test_socks5_relay_accepts_a_domain_name_target(self):
        """ATYP=3 must be decoded, not rejected by the idna error handler.

        curl/browsers send hostnames as domain names, so a relay that only
        works with numeric targets passes every numeric test and fails every
        real request. The old code called bytes.decode("idna", "replace"),
        which raises "Unsupported error handling: replace" and answered
        SOCKS5 with a generic failure.
        """
        echo = socket.socket()
        echo.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        echo.bind(("127.0.0.1", 0))
        echo.listen(1)
        echo_port = echo.getsockname()[1]

        def serve():
            try:
                conn, _ = echo.accept()
            except OSError:
                return
            try:
                conn.sendall(conn.recv(64))
            finally:
                conn.close()

        threading.Thread(target=serve, daemon=True).start()
        relay_port = free_port()
        relay_root = Path(tempfile.mkdtemp(prefix="ouc-relay."))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("OUC_", "FAKE_"))}
        env.update(OUC_STATE_DIR=str(relay_root), OUC_RISEUP_TUN_IP="")
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "ouc.py"), "riseup-socks",
             "--allow-unbound", "--listen", f"127.0.0.1:{relay_port}",
             "--iface", "lo", "--tun-ip", "0.0.0.0", "--dns", "127.0.0.1"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            for _ in range(80):
                try:
                    with socket.create_connection(("127.0.0.1", relay_port),
                                                  timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                self.fail("riseup-socks did not listen")
            sock = socket.create_connection(("127.0.0.1", relay_port), timeout=5)
            try:
                sock.sendall(b"\x05\x01\x00")
                self.assertEqual(sock.recv(2), b"\x05\x00")
                host = b"127.0.0.1"
                sock.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host
                             + struct.pack("!H", echo_port))
                reply = sock.recv(10)
                self.assertEqual(reply[:2], b"\x05\x00", reply)
                sock.sendall(b"domain-name-target\n")
                self.assertEqual(sock.recv(64), b"domain-name-target\n")
            finally:
                sock.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            echo.close()
            shutil.rmtree(relay_root, ignore_errors=True)


@unittest.skipUnless(os.geteuid() == 0,
                     "Riseup needs root to create the (fake) tunnel")
class RiseupRotation(unittest.TestCase):
    def test_rotation_cycles_gateways_and_updates_state(self):
        with RiseupFixture() as f:
            first = f.command("hop", "--backend", "riseup")
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertIn("riseup", first.stdout.lower())
            st = f.read_state()
            self.assertEqual(st["active_backend"], "riseup")
            self.assertEqual(st["riseup_gateway"], "vpn01.riseup.test")
            self.assertEqual(st["current"], "203.0.113.101")
            self.assertEqual(st["hops"], 1)
            self.assertEqual(st["riseup_rotations"], 1)
            self.assertEqual(st["active_socks_port"], f.riseup_port)
            first_generation = st["route_generation"]
            self.assertGreaterEqual(first_generation, 1)

            config = (f.state / "riseup" / "openvpn.conf").read_text()
            self.assertIn("remote 203.0.113.11 443", config)
            self.assertIn("route-nopull", config)
            starts = f.openvpn_starts()
            self.assertEqual(len([e for e in starts
                                  if e.get("event") == "start"]), 1)
            self.assertEqual(starts[0]["proxy_env"], {})
            relays = [e for e in f.relay_starts()
                      if e.get("event") == "start"]
            self.assertEqual(len(relays), 1)
            self.assertEqual(relays[0]["iface"], "ouc-riseup")
            self.assertEqual(relays[0]["tun_ip"], "10.41.0.14")

            status = f.command("status", "--json")
            self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
            data = json.loads(status.stdout)
            self.assertEqual(data["backends"]["active"], "riseup")
            self.assertTrue(data["backends"]["riseup"]["running"])
            self.assertTrue(data["backends"]["riseup"]["socks_open"])
            self.assertEqual(data["backends"]["riseup"]["gateway"],
                             "vpn01.riseup.test")

            doctor = f.command("doctor")
            self.assertIn("riseup fallback", doctor.stdout + doctor.stderr)

            second = f.command("hop", "--backend", "riseup")
            self.assertEqual(second.returncode, 0,
                             second.stdout + second.stderr)
            st = f.read_state()
            self.assertEqual(st["riseup_gateway"], "vpn02.riseup.test")
            self.assertEqual(st["current"], "203.0.113.102")
            self.assertEqual(st["hops"], 2)
            self.assertEqual(st["riseup_rotations"], 2)
            self.assertGreater(st["route_generation"], first_generation)
            self.assertEqual(len([e for e in f.openvpn_starts()
                                  if e.get("event") == "start"]), 2)
            self.assertEqual(f.read_state()["riseup_gateway_index"], 2)

            old = f.pidfile("openvpn.pid")
            self.assertTrue(old)
            # The new tunnel owns the pidfile; the old process must be gone.
            self.assertTrue(wait_gone(int(starts[0]["pid"])))
    def test_plain_hop_honours_the_riseup_backend_mode(self):
        with RiseupFixture() as f:
            result = f.command("hop", extra={"OUC_BACKEND_MODE": "riseup"})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(f.read_state()["active_backend"], "riseup")

    def test_stop_kills_the_tunnel_and_the_relay(self):
        with RiseupFixture() as f:
            hop = f.command("hop", "--backend", "riseup")
            self.assertEqual(hop.returncode, 0, hop.stdout + hop.stderr)
            tunnel_pid = f.pidfile("openvpn.pid")
            relay_pid = f.pidfile("relay.pid")
            self.assertTrue(tunnel_pid)
            self.assertTrue(relay_pid)
            self.assertTrue(alive(tunnel_pid))
            self.assertTrue(alive(relay_pid))
            stopped = f.command("stop")
            self.assertEqual(stopped.returncode, 0,
                             stopped.stdout + stopped.stderr)
            self.assertTrue(wait_gone(tunnel_pid))
            self.assertTrue(wait_gone(relay_pid))
            self.assertFalse((f.state / "riseup" / "openvpn.pid").exists())
            self.assertFalse((f.state / "riseup" / "relay.pid").exists())

    def test_a_failed_riseup_rotation_restores_warp_and_stops_everything(self):
        with RiseupFixture() as f:
            # Every gateway reports the host's own address: the leak guard must
            # reject them all, then restore the previous route and leave no
            # tunnel or relay behind.
            leak = "203.0.113.101"
            (f.root / "riseup.json").write_text(json.dumps({
                "by_gateway": {host: leak for host in
                               ("vpn01.riseup.test", "vpn02.riseup.test",
                                "vpn03.riseup.test", "vpn04.riseup.test")},
                "ips": [leak], "index": 0}))
            result = f.command("hop", "--backend", "riseup",
                               extra={"OUC_HOST_DIRECT_IP": leak})
            self.assertEqual(result.returncode, 1,
                             result.stdout + result.stderr)
            st = f.read_state()
            self.assertEqual(st["active_backend"], "warp")
            self.assertIn("no working Riseup exit", st["last_error"])
            self.assertEqual(f.pidfile("openvpn.pid"), 0)
            self.assertEqual(f.pidfile("relay.pid"), 0)
            starts = [e for e in f.openvpn_starts()
                      if e.get("event") == "start"]
            self.assertTrue(starts)
            for entry in starts:
                self.assertTrue(wait_gone(int(entry["pid"])), entry)

    def test_psiphon_to_riseup_stops_the_old_fallback(self):
        with RiseupFixture() as f:
            first = f.command("hop", "--backend", "psiphon")
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            ps_pid = int((f.state / "psiphon" / "psiphon.pid").read_text())
            self.assertTrue(alive(ps_pid))
            second = f.command("hop", "--backend", "riseup")
            self.assertEqual(second.returncode, 0,
                             second.stdout + second.stderr)
            self.assertEqual(f.read_state()["active_backend"], "riseup")
            self.assertTrue(wait_gone(ps_pid))
            self.assertFalse((f.state / "psiphon" / "psiphon.pid").exists())

    def test_return_to_warp_stops_the_riseup_tunnel(self):
        with RiseupFixture() as f:
            first = f.command("hop", "--backend", "riseup")
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            tunnel_pid = f.pidfile("openvpn.pid")
            relay_pid = f.pidfile("relay.pid")
            self.assertTrue(tunnel_pid)
            self.assertTrue(relay_pid)
            returned = f.command("hop", "--backend", "warp")
            self.assertEqual(returned.returncode, 0,
                             returned.stdout + returned.stderr)
            self.assertEqual(f.read_state()["active_backend"], "warp")
            self.assertTrue(wait_gone(tunnel_pid))
            self.assertTrue(wait_gone(relay_pid))
            self.assertFalse((f.state / "riseup" / "openvpn.pid").exists())
            self.assertFalse((f.state / "riseup" / "relay.pid").exists())

    def test_contended_hops_hold_the_rotation_lease(self):
        with RiseupFixture() as f:
            from concurrent.futures import ThreadPoolExecutor
            f.env["FAKE_RISEUP_RELAY_DELAY"] = "3.0"
            barrier = threading.Barrier(2)

            def contend(_):
                barrier.wait(timeout=10)
                return f.command("hop", "--backend", "riseup", timeout=60)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(contend, range(2)))
            codes = sorted(r.returncode for r in results)
            self.assertIn(0, codes)
            self.assertEqual(len([e for e in f.openvpn_starts()
                                  if e.get("event") == "start"]), 1)
            self.assertEqual(f.read_state()["active_backend"], "riseup")
            combined = "".join(r.stdout + r.stderr for r in results)
            self.assertIn("rotation already in progress", combined)

    def test_riseup_does_not_inherit_the_bridge_proxy(self):
        with RiseupFixture() as f:
            result = f.command(
                "hop", "--backend", "riseup",
                extra={"HTTP_PROXY": "http://127.0.0.1:9",
                       "HTTPS_PROXY": "http://127.0.0.1:9",
                       "http_proxy": "http://127.0.0.1:9",
                       "https_proxy": "http://127.0.0.1:9"})
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            starts = [e for e in f.openvpn_starts()
                      if e.get("event") == "start"]
            self.assertTrue(starts)
            self.assertEqual(starts[-1]["proxy_env"], {})


class RiseupProxyRotation(unittest.TestCase):
    """End-to-end proxy mode: no openvpn process, no TUN, no relay."""

    def test_proxy_mode_rotates_without_openvpn_or_tun(self):
        with RiseupFixture(extra_env={
            "OUC_RISEUP_MODE": "proxy",
            "OUC_RISEUP_PROXY_BIN": str(HELPER / "fake_riseup_proxy.py"),
            # The sandbox guard only accepts shipped fakes. This path is a
            # fake that does not exist, proving proxy mode never touches it.
            "OUC_RISEUP_BIN": str(HELPER / "fake_missing_openvpn.py"),
        }) as f:
            result = f.command("hop", "--backend", "riseup")
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            st = f.read_state()
            self.assertEqual(st["active_backend"], "riseup")
            self.assertEqual(st["riseup_gateway"], "vpn01.riseup.test")
            self.assertEqual(st["active_socks_port"], f.riseup_port)
            config = f.read_file(f.state / "riseup" / "openvpn.conf")
            self.assertIn("dev tun", config)
            self.assertNotIn("route-nopull", config)
            self.assertNotIn("persist-tun", config)
            self.assertEqual(f.openvpn_starts(), [])
            self.assertEqual(f.relay_starts(), [])
            starts = [e for e in f.proxy_starts()
                      if e.get("event") == "start"]
            self.assertEqual(len(starts), 1)
            self.assertEqual(starts[0]["dns"], "10.41.0.1")
            self.assertEqual(starts[0]["proxy_env"], {})
            self.assertIn("dev tun", starts[0]["config_body"])
            status = f.command("status", "--json")
            self.assertEqual(status.returncode, 0,
                             status.stdout + status.stderr)
            data = json.loads(status.stdout)
            self.assertEqual(data["backends"]["riseup"]["mode"], "proxy")
            self.assertTrue(data["backends"]["riseup"]["running"])
            self.assertTrue(data["backends"]["riseup"]["socks_open"])
            doctor = f.command("doctor")
            self.assertIn("riseup fallback (proxy)",
                          doctor.stdout + doctor.stderr)
            pid = int(f.read_file(
                f.state / "riseup" / "openvpn.pid").split()[0])
            self.assertTrue(pid)
            stopped = f.command("stop")
            self.assertEqual(stopped.returncode, 0,
                             stopped.stdout + stopped.stderr)
            self.assertTrue(wait_gone(pid))
            self.assertFalse((f.state / "riseup" / "openvpn.pid").exists())

    def test_proxy_mode_runs_without_sudo_or_a_system_supervisor(self):
        """A portable user-level supervisor carries the whole hop with no root."""
        helper_pid = 0
        with RiseupFixture(extra_env={
            "OUC_RISEUP_MODE": "proxy",
            "OUC_RISEUP_PROXY_BIN": str(HELPER / "fake_riseup_proxy.py"),
            "OUC_RISEUP_BIN": str(HELPER / "fake_missing_openvpn.py"),
        }) as f:
            try:
                started = f.command_as_user("start", "--portable")
                self.assertEqual(started.returncode, 0,
                                 started.stdout + started.stderr)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    status = f.command_as_user("status", "--json")
                    if status.returncode == 0:
                        break
                    time.sleep(0.25)
                else:
                    self.fail("portable supervisor did not become ready")

                hopped = f.command_as_user("hop", "--backend", "riseup",
                                           "--wait", "20")
                self.assertEqual(hopped.returncode, 0,
                                 hopped.stdout + hopped.stderr)
                st = f.read_state()
                self.assertEqual(st["active_backend"], "riseup")
                self.assertEqual(st["active_socks_port"], f.riseup_port)
                self.assertEqual(f.openvpn_starts(), [])
                self.assertEqual(f.relay_starts(), [])
                starts = [e for e in f.proxy_starts()
                          if e.get("event") == "start"]
                self.assertEqual(len(starts), 1)
                helper_pid = int(f.read_file(
                    f.state / "riseup" / "openvpn.pid").split()[0])
                self.assertTrue(alive(helper_pid))
                if os.geteuid() == 0:
                    # The demoted child, not root, owns the helper process.
                    self.assertEqual(
                        os.stat(f.root / "riseup-proxy.log").st_uid,
                        _test_uid())
            finally:
                stopped = f.command_as_user("stop")
            self.assertEqual(stopped.returncode, 0,
                             stopped.stdout + stopped.stderr)
            self.assertTrue(wait_gone(helper_pid))
            self.assertFalse((f.state / "riseup" / "openvpn.pid").exists())


class RiseupSupervisorFallback(unittest.TestCase):
    """A hard helper failure must escalate, not restart the same gateway."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ouc-riseup-sup.")
        self.root = Path(self.tmp.name)
        self.cfg = cfg_namespace(self.root)
        self.cfg.riseup_mode = "proxy"
        self.cfg.riseup_proxy_bin = str(HELPER / "fake_riseup_proxy.py")
        self.marker = Path(self.cfg.riseup_config + ".singbox.json.failed")
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        self.sup = object.__new__(ouc.Supervisor)
        self.sup.cfg = self.cfg
        self.sup.log = ouc.Log(str(self.root / "supervisor.log"))
        self.sup.state = mock.Mock()
        self.sup.state.load.return_value = {"riseup_gateway": "vpn01.riseup.test"}
        self.sup.fw = mock.Mock()

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_fresh_helper_failure_escalates_to_psiphon(self):
        self.marker.write_text(f"{int(time.time())} OpenVPN tunnel failed 3 "
                               "consecutive SOCKS5 probes")
        with mock.patch.object(ouc.Riseup, "connected", return_value=False), \
             mock.patch.object(ouc.Psiphon, "available",
                               return_value=(True, "ok")), \
             mock.patch.object(ouc, "rotate",
                               return_value={"ok": True}) as rotate_mock:
            self.sup.ensure_riseup()
        rotate_mock.assert_called_once()
        self.assertEqual(rotate_mock.call_args.kwargs.get("backend"),
                         ouc.BACKEND_PSIPHON)
        self.assertFalse(self.marker.exists(), "marker must be consumed once")
        self.assertIn("supervisor gave up",
                      (self.root / "supervisor.log").read_text())

    def test_no_psiphon_falls_back_to_the_configured_ladder(self):
        self.marker.write_text(f"{int(time.time())} helper exited non-zero")
        with mock.patch.object(ouc.Riseup, "connected", return_value=False), \
             mock.patch.object(ouc.Psiphon, "available",
                               return_value=(False, "not installed")), \
             mock.patch.object(ouc, "rotate",
                               return_value={"ok": True}) as rotate_mock:
            self.sup.ensure_riseup()
        rotate_mock.assert_called_once()
        self.assertIn(rotate_mock.call_args.kwargs.get("backend"), (None, ""))

    def test_a_stale_failure_marker_is_ignored(self):
        self.marker.write_text("old failure")
        old = time.time() - 3600
        os.utime(self.marker, (old, old))
        self.assertEqual(ouc.Riseup(self.cfg).consume_failure(), "")
        self.assertFalse(self.marker.exists())

    def test_a_connected_helper_discards_a_leftover_marker(self):
        self.marker.write_text(f"{int(time.time())} old failure")
        with mock.patch.object(ouc.Riseup, "connected", return_value=True), \
             mock.patch.object(ouc, "rotate",
                               return_value={"ok": True}) as rotate_mock:
            self.sup.ensure_riseup()
        rotate_mock.assert_not_called()
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
