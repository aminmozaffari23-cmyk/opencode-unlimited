#!/usr/bin/env python3
"""Offline checks for the bundled Riseup userspace proxy.

The helper is a small Go launcher; the data plane is sing-box built from a
pinned commit with a strict-TLS patch for sing-openvpn. These tests never
contact Riseup and never need root or a TUN device. They cover:

  * the profile-to-sing-box mapping (server_name, DNS, routing, listener),
  * rejection of profiles that cannot be verified (no TLS name, tls-crypt),
  * the strict-TLS patch and the build script's refusal to ship
    InsecureSkipVerify: true,
  * the checksum-pinned prebuilt path,
  * the helper's own Go unit tests when a Go toolchain is available.

A live tunnel/leak check lives in the qualification run, not here.
"""
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER_DIR = ROOT / "helpers" / "riseup-proxy"
BUILD = HELPER_DIR / "build.sh"
PATCH = HELPER_DIR / "patches" / "sing-openvpn-strict-tls.patch"


def go_bin() -> str:
    return os.environ.get("GO") or shutil.which("go") or ""


def run(argv, **kwargs):
    # The suite may run as root; keep Go's build cache out of the login user's
    # home so a later unprivileged build can still write to it.
    env = kwargs.pop("env", None) or dict(os.environ)
    env.setdefault("GOCACHE",
                   str(Path(tempfile.gettempdir()) / "ouc-t108-gocache"))
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, env=env, **kwargs)


def write_profile(directory: Path, remote: str, extra: str = "") -> Path:
    # Deliberately invalid placeholders; the helper only checks the PEM markers.
    (directory / "ca.crt").write_text(
        "-----BEGIN CERTIFICATE-----\nplaceholder-not-a-real-ca\n"
        "-----END CERTIFICATE-----\n")
    (directory / "client.pem").write_text(
        "-----BEGIN CERTIFICATE-----\nplaceholder-not-a-real-cert\n"
        "-----END CERTIFICATE-----\n"
        "-----BEGIN PRIVATE KEY-----\nplaceholder-not-a-real-key\n"
        "-----END PRIVATE KEY-----\n")
    profile = directory / "openvpn.conf"
    profile.write_text("\n".join([
        "client",
        "dev tun",
        "dev-type tun",
        "proto udp4",
        f"remote {remote}",
        "nobind",
        "remote-cert-tls server",
        "auth SHA512",
        "cipher AES-256-GCM",
        "data-ciphers AES-256-GCM",
        "tls-cipher TLS-ECDHE-ECDSA-WITH-AES-256-GCM-SHA384",
        "tls-version-min 1.2",
        "auth-nocache",
        "verb 3",
        "ca ca.crt",
        "cert client.pem",
        "key client.pem",
        "ping 10",
        "ping-restart 60",
        extra,
        "",
    ]))
    return profile


def fake_sing_box(directory: Path, tags: str = "with_openvpn",
                  mode: str = "ok") -> Path:
    """A tiny stand-in for `sing-box run -c <config>`.

    It serves the SOCKS5 inbound described by the generated JSON so the
    helper's health probe can succeed. `mode` selects a failure shape:
    `exit` dies before listening, `refuse` accepts the greeting but rejects
    every CONNECT, and `flaky` succeeds three times and then rejects.
    """
    path = directory / "sing-box"
    path.write_text(f"""#!/usr/bin/env python3
import json
import os
import signal
import socket
import sys
import threading

MODE = {mode!r}
if len(sys.argv) > 1 and sys.argv[1] == "version":
    print("sing-box version test-build")
    print("Tags: {tags}")
    sys.exit(0)
if MODE == "exit":
    print("simulated sing-box startup failure", file=sys.stderr)
    sys.exit(1)
config_path = sys.argv[sys.argv.index("-c") + 1]
with open(config_path, encoding="utf-8") as fh:
    config = json.load(fh)
inbound = config["inbounds"][0]
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind((inbound.get("listen", "127.0.0.1"), inbound["listen_port"]))
server.listen(16)
server.settimeout(0.2)
stop = threading.Event()
state = {{"connects": 0}}

def handle(conn):
    try:
        greeting = conn.recv(3)
        if len(greeting) < 3:
            return
        conn.sendall(b"\\x05\\x00")
        head = conn.recv(4)
        if len(head) < 4:
            return
        atyp = head[3]
        if atyp == 1:
            conn.recv(4)
        elif atyp == 4:
            conn.recv(16)
        elif atyp == 3:
            length = conn.recv(1)
            conn.recv(length[0] if length else 0)
        else:
            return
        conn.recv(2)
        state["connects"] += 1
        failed = MODE == "refuse" or (MODE == "flaky" and state["connects"] > 3)
        reply = 0x05 if failed else 0x00
        conn.sendall(bytes([0x05, reply, 0x00, 0x01, 0, 0, 0, 0, 0, 0]))
    finally:
        conn.close()

def accept():
    while not stop.is_set():
        try:
            conn, _ = server.accept()
        except socket.timeout:
            continue
        except OSError:
            return
        threading.Thread(target=handle, args=(conn,), daemon=True).start()

threading.Thread(target=accept, daemon=True).start()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
signal.signal(signal.SIGINT, lambda *_: stop.set())
while not stop.wait(0.2):
    pass
server.close()
""")
    path.chmod(0o755)
    return path


class BuildPolicy(unittest.TestCase):
    def test_patch_verifies_the_certificate_name(self):
        text = PATCH.read_text()
        added = [line[1:] for line in text.splitlines()
                 if line.startswith("+") and not line.startswith("+++")]
        added_text = "\n".join(added)
        self.assertIn("InsecureSkipVerify: false", added_text)
        self.assertIn("ServerName:         tlsOptions.VerifyX509Name",
                      added_text)
        self.assertIn("strict TLS build requires tls.server_name", added_text)
        self.assertNotIn("InsecureSkipVerify: true", added_text)
        # The patch is only meaningful against the pinned library version.
        self.assertIn("@@", text)

    def test_build_script_refuses_an_insecure_dependency(self):
        text = BUILD.read_text()
        self.assertIn("64417bc8e802367a2fb25edaddf6dee06bbed29c", text)
        self.assertIn("v0.1.1-0.20261125120933-28a40b4ceb1f", text)
        self.assertIn("grep -q 'InsecureSkipVerify: true'", text)
        self.assertIn("strict-TLS patch left InsecureSkipVerify: true", text)
        self.assertIn("--sha256", text)
        self.assertIn("checksum does not match", text)
        self.assertIn("-tags with_openvpn", text)
        self.assertIn("CGO_ENABLED=0", text)
        self.assertIn("GO_BIN", text)

    def test_launcher_has_no_tls_override_of_its_own(self):
        text = (HELPER_DIR / "main.go").read_text()
        self.assertNotIn("InsecureSkipVerify", text)
        self.assertNotIn("crypto/tls", text)
        # The launcher must not silently accept a profile without a name.
        self.assertIn("TLS server name is required", text)
        self.assertIn("ouc-tls-server-name", text)
        # A default sing-box build must be rejected before a hop.
        self.assertIn("built without the openvpn tag", text)

    def test_installer_wires_the_bundled_helper(self):
        text = (ROOT / "install.sh").read_text()
        self.assertIn("--with-riseup-proxy", text)
        self.assertIn("--without-riseup-proxy", text)
        self.assertIn("OUC_RISEUP_PROXY_PREBUILT_URL", text)
        self.assertIn("OUC_RISEUP_PROXY_PREBUILT_SHA256", text)
        self.assertIn("RISEUP_PROXY_ACTIVE", text)
        self.assertIn("OUC_RISEUP_MODE=proxy", text)
        self.assertIn("helpers/riseup-proxy/build.sh", text)

    def test_go_module_is_stdlib_only(self):
        text = (HELPER_DIR / "go.mod").read_text()
        self.assertIn("module opencode-unlimited/helpers/riseup-proxy", text)
        self.assertNotIn("require", text)

    def test_build_script_is_syntactically_valid(self):
        result = run(["bash", "-n", str(BUILD)])
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run(["bash", str(BUILD), "--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--prebuilt", result.stdout)
        self.assertIn("--sing-box-only", result.stdout)


@unittest.skipUnless(go_bin(), "Go toolchain is not installed")
class Launcher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ouc-riseup-helper.")
        self.root = Path(self.tmp.name)
        self.sing_box = fake_sing_box(self.root)
        self.helper = self.root / "ouc-riseup-proxy"
        result = run([go_bin(), "build", "-trimpath", "-buildvcs=false",
                      "-o", str(self.helper), "."], cwd=HELPER_DIR)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.env = dict(os.environ)
        self.env["OUC_SING_BOX_BIN"] = str(self.sing_box)

    def tearDown(self):
        self.tmp.cleanup()

    def helper_run(self, *args):
        return run([str(self.helper), *args], env=self.env)

    def helper_popen(self, *args):
        return subprocess.Popen(
            [str(self.helper), *args], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=self.env)

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def test_version_and_check(self):
        result = self.helper_run("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip())
        result = self.helper_run("--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sing-box version test-build", result.stdout)
        self.assertIn("tags: with_openvpn", result.stdout)

    def test_check_rejects_a_build_without_the_openvpn_tag(self):
        # A default sing-box build fails only when the endpoint is constructed;
        # the helper's self-check must catch it before a hop.
        fake_sing_box(self.root, tags="")
        result = self.helper_run("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("openvpn tag", result.stderr)

    def test_profile_maps_to_strict_sing_box(self):
        profile = write_profile(self.root, "203.0.113.10 1194",
                                "# ouc-tls-server-name vpn02-par")
        result = self.helper_run("--config", str(profile), "--listen",
                                 "127.0.0.1:19081", "--print-config")
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertNotIn("insecure", result.stdout.lower())
        endpoint = config["endpoints"][0]
        self.assertEqual(endpoint["type"], "openvpn-client")
        self.assertEqual(endpoint["server"], "203.0.113.10")
        self.assertEqual(endpoint["server_port"], 1194)
        self.assertEqual(endpoint["network"], "udp4")
        self.assertEqual(endpoint["auth"], "SHA512")
        self.assertEqual(endpoint["data_ciphers"], ["AES-256-GCM"])
        tls = endpoint["tls"]
        self.assertEqual(tls["server_name"], "vpn02-par")
        self.assertEqual(tls["remote_certificate_tls"], "server")
        self.assertEqual(tls["version_min"], "1.2")
        self.assertIn("certificate_path", tls)
        self.assertIn("client_certificate_path", tls)
        self.assertIn("client_key_path", tls)
        inbound = config["inbounds"][0]
        self.assertEqual(inbound["type"], "socks")
        self.assertEqual(inbound["listen"], "127.0.0.1")
        self.assertEqual(inbound["listen_port"], 19081)
        dns = config["dns"]["servers"][0]
        self.assertEqual(dns["type"], "openvpn")
        self.assertEqual(dns["endpoint"], "riseup")
        self.assertEqual(config["route"]["final"], "riseup")
        self.assertEqual(config["route"]["default_domain_resolver"],
                         "riseup-dns")
        self.assertEqual(config["route"]["rules"][0]["outbound"], "riseup")

    def test_ip_gateway_requires_an_explicit_tls_name(self):
        profile = write_profile(self.root, "203.0.113.10 1194")
        result = self.helper_run("--config", str(profile), "--print-config")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("TLS server name", result.stderr)

    def test_hostname_derives_the_short_name(self):
        profile = write_profile(self.root, "vpn02-par.riseup.net 1194")
        result = self.helper_run("--config", str(profile), "--print-config")
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(config["endpoints"][0]["tls"]["server_name"],
                         "vpn02-par")

    def test_control_channel_wrappers_are_rejected(self):
        profile = write_profile(self.root, "203.0.113.10 1194",
                                "# ouc-tls-server-name vpn02-par\n"
                                "tls-crypt tls.key")
        result = self.helper_run("--config", str(profile), "--print-config")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tls-crypt", result.stderr)

    def test_generated_config_is_private_and_supervises_sing_box(self):
        profile = write_profile(self.root, "203.0.113.10 1194",
                                "# ouc-tls-server-name vpn02-par")
        proc = self.helper_popen(
            "--config", str(profile), "--listen", "127.0.0.1:19081",
            "--startup-timeout", "5s", "--health-interval", "200ms")
        ready = Path(str(profile) + ".singbox.json.ready")
        try:
            self.assertTrue(self.wait_for(ready.exists),
                            "helper never wrote its readiness marker")
            generated = Path(str(profile) + ".singbox.json")
            self.assertTrue(generated.is_file())
            self.assertEqual(generated.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("insecure", generated.read_text().lower())
            child_pid = int(ready.read_text().split()[0])
            self.assertGreater(child_pid, 0)
        finally:
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertFalse(ready.exists())
        self.assertFalse(Path(str(profile) + ".singbox.json.failed").exists(),
                         "a clean shutdown must not leave a failure marker")

    def test_sing_box_exit_before_healthy_is_non_zero(self):
        fake_sing_box(self.root, mode="exit")
        profile = write_profile(self.root, "203.0.113.10 1194",
                                "# ouc-tls-server-name vpn02-par")
        proc = self.helper_popen(
            "--config", str(profile), "--listen", "127.0.0.1:19081",
            "--startup-timeout", "5s", "--health-interval", "200ms")
        out, err = proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("exited before the tunnel was healthy", err)
        self.assertFalse(Path(str(profile) + ".singbox.json.ready").exists())
        failed = Path(str(profile) + ".singbox.json.failed")
        self.assertTrue(failed.exists(), "helper left no failure marker")
        self.assertIn("exited before the tunnel was healthy",
                      failed.read_text(errors="replace"))

    def test_unhealthy_startup_exits_non_zero(self):
        fake_sing_box(self.root, mode="refuse")
        profile = write_profile(self.root, "203.0.113.10 1194",
                                "# ouc-tls-server-name vpn02-par")
        proc = self.helper_popen(
            "--config", str(profile), "--listen", "127.0.0.1:19081",
            "--startup-timeout", "1500ms", "--health-interval", "200ms")
        out, err = proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("health probe", err)
        self.assertFalse(Path(str(profile) + ".singbox.json.ready").exists())
        failed = Path(str(profile) + ".singbox.json.failed")
        self.assertTrue(failed.exists(), "helper left no failure marker")
        self.assertIn("health probe", failed.read_text(errors="replace"))

    def test_failed_health_probe_kills_sing_box_and_exits_non_zero(self):
        fake_sing_box(self.root, mode="flaky")
        profile = write_profile(self.root, "203.0.113.10 1194",
                                "# ouc-tls-server-name vpn02-par")
        proc = self.helper_popen(
            "--config", str(profile), "--listen", "127.0.0.1:19081",
            "--startup-timeout", "5s", "--health-interval", "200ms",
            "--health-failures", "2")
        ready = Path(str(profile) + ".singbox.json.ready")
        try:
            self.assertTrue(self.wait_for(ready.exists),
                            "helper never became healthy")
            child_pid = int(ready.read_text().split()[0])
            out, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("consecutive SOCKS5 probes", err)
        self.assertFalse(ready.exists())
        failed = Path(str(profile) + ".singbox.json.failed")
        self.assertTrue(failed.exists(), "helper left no failure marker")
        self.assertIn("consecutive SOCKS5 probes",
                      failed.read_text(errors="replace"))
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)

    def test_bad_listen_port_is_refused(self):
        profile = write_profile(self.root, "203.0.113.10 1194",
                                "# ouc-tls-server-name vpn02-par")
        result = self.helper_run("--config", str(profile), "--listen",
                                 "127.0.0.1:0", "--print-config")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("port", result.stderr)

    def test_go_unit_tests(self):
        result = run([go_bin(), "test", "./..."], cwd=HELPER_DIR)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class Prebuilt(unittest.TestCase):
    def test_checksum_pinned_tarball_is_installed(self):
        with tempfile.TemporaryDirectory(prefix="ouc-riseup-prebuilt.") as tmp:
            root = Path(tmp)
            package = root / "package"
            package.mkdir()
            helper = package / "ouc-riseup-proxy"
            helper.write_text("#!/bin/sh\nexit 0\n")
            helper.chmod(0o755)
            sing_box = package / "sing-box"
            sing_box.write_text(
                "#!/bin/sh\n"
                "if [ \"${1:-}\" = version ]; then\n"
                "  echo 'sing-box version prebuilt'\n"
                "  echo 'Tags: with_openvpn'\n"
                "fi\n"
                "exit 0\n")
            sing_box.chmod(0o755)
            archive = root / "package.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                tar.add(helper, arcname="ouc-riseup-proxy")
                tar.add(sing_box, arcname="sing-box")
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            prefix = root / "install"
            result = run(["bash", str(BUILD), "--prefix", str(prefix),
                          "--prebuilt", archive.as_uri(),
                          "--sha256", digest])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((prefix / "ouc-riseup-proxy").is_file())
            self.assertTrue((prefix / "sing-box").is_file())
            self.assertEqual(
                (prefix / "ouc-riseup-proxy").stat().st_mode & 0o777, 0o755)

    def test_prebuilt_requires_a_checksum(self):
        with tempfile.TemporaryDirectory(prefix="ouc-riseup-prebuilt.") as tmp:
            root = Path(tmp)
            archive = root / "package.tar.gz"
            with tarfile.open(archive, "w:gz"):
                pass
            result = run(["bash", str(BUILD), "--prefix", str(root / "install"),
                          "--prebuilt", archive.as_uri()])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("sha256", result.stdout + result.stderr)

    def test_prebuilt_rejects_a_wrong_checksum(self):
        with tempfile.TemporaryDirectory(prefix="ouc-riseup-prebuilt.") as tmp:
            root = Path(tmp)
            archive = root / "package.tar.gz"
            with tarfile.open(archive, "w:gz"):
                pass
            result = run(["bash", str(BUILD), "--prefix", str(root / "install"),
                          "--prebuilt", archive.as_uri(),
                          "--sha256", "0" * 64])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("checksum", result.stdout + result.stderr)

    def test_prebuilt_rejects_a_sing_box_without_the_openvpn_tag(self):
        with tempfile.TemporaryDirectory(prefix="ouc-riseup-prebuilt.") as tmp:
            root = Path(tmp)
            package = root / "package"
            package.mkdir()
            helper = package / "ouc-riseup-proxy"
            helper.write_text("#!/bin/sh\nexit 0\n")
            helper.chmod(0o755)
            sing_box = package / "sing-box"
            sing_box.write_text(
                "#!/bin/sh\n"
                "if [ \"${1:-}\" = version ]; then echo 'Tags:'; fi\n"
                "exit 0\n")
            sing_box.chmod(0o755)
            archive = root / "package.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                tar.add(helper, arcname="ouc-riseup-proxy")
                tar.add(sing_box, arcname="sing-box")
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            result = run(["bash", str(BUILD), "--prefix", str(root / "install"),
                          "--prebuilt", archive.as_uri(),
                          "--sha256", digest])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("openvpn tag", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
