package main

import (
	"encoding/json"
	"io"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

const (
	// Deliberately invalid placeholder material: parseProfile only checks that
	// the PEM markers are present, and no test ever uses these bytes as a real
	// certificate or key.
	testCA = `-----BEGIN CERTIFICATE-----
placeholder-not-a-real-ca
-----END CERTIFICATE-----
`
	testCert = `-----BEGIN CERTIFICATE-----
placeholder-not-a-real-cert
-----END CERTIFICATE-----
-----BEGIN PRIVATE KEY-----
placeholder-not-a-real-key
-----END PRIVATE KEY-----
`
)

func writeTestFile(t *testing.T, dir, name, body string) string {
	t.Helper()
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func writeTestProfile(t *testing.T, remote, extra string) (string, string, string) {
	t.Helper()
	dir := t.TempDir()
	ca := writeTestFile(t, dir, "ca.crt", testCA)
	cert := writeTestFile(t, dir, "client.pem", testCert)
	profile := strings.Join([]string{
		"client",
		"dev tun",
		"dev-type tun",
		"proto udp4",
		"remote " + remote,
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
	}, "\n")
	path := writeTestFile(t, dir, "openvpn.conf", profile)
	return path, ca, cert
}

func TestParseProfileAndConfig(t *testing.T) {
	path, ca, cert := writeTestProfile(t, "203.0.113.10 1194", "# ouc-tls-server-name vpn02-par")
	p, err := parseProfile(path)
	if err != nil {
		t.Fatal(err)
	}
	if p.RemoteHost != "203.0.113.10" || p.RemotePort != 1194 {
		t.Fatalf("unexpected remote: %+v", p)
	}
	if p.TLSServerName != "vpn02-par" {
		t.Fatalf("unexpected TLS server name: %q", p.TLSServerName)
	}
	if p.CAPath != ca || p.CertPath != cert || p.KeyPath != cert {
		t.Fatalf("unexpected paths: %+v", p)
	}
	encoded, err := json.Marshal(p.singBoxConfig("127.0.0.1", 19080))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(encoded), "insecure") {
		t.Fatalf("generated config mentions insecure TLS: %s", encoded)
	}
	var config map[string]any
	if err := json.Unmarshal(encoded, &config); err != nil {
		t.Fatal(err)
	}
	inbounds := config["inbounds"].([]any)
	inbound := inbounds[0].(map[string]any)
	if inbound["listen_port"].(float64) != 19080 {
		t.Fatalf("unexpected inbound: %+v", inbound)
	}
	endpoints := config["endpoints"].([]any)
	endpoint := endpoints[0].(map[string]any)
	if endpoint["server"] != "203.0.113.10" || endpoint["network"] != "udp4" {
		t.Fatalf("unexpected endpoint: %+v", endpoint)
	}
	tls := endpoint["tls"].(map[string]any)
	if tls["server_name"] != "vpn02-par" {
		t.Fatalf("unexpected TLS server name: %+v", tls)
	}
	if tls["remote_certificate_tls"] != "server" {
		t.Fatalf("unexpected certificate purpose: %+v", tls)
	}
	if tls["client_key_path"] != cert || tls["client_certificate_path"] != cert {
		t.Fatalf("unexpected client material: %+v", tls)
	}
	dns := config["dns"].(map[string]any)
	servers := dns["servers"].([]any)
	server := servers[0].(map[string]any)
	if server["type"] != "openvpn" || server["endpoint"] != "riseup" {
		t.Fatalf("unexpected DNS server: %+v", server)
	}
	route := config["route"].(map[string]any)
	rules := route["rules"].([]any)
	rule := rules[0].(map[string]any)
	if rule["outbound"] != "riseup" {
		t.Fatalf("unexpected route rule: %+v", rule)
	}
}

func TestMissingTLSNameForIP(t *testing.T) {
	path, _, _ := writeTestProfile(t, "203.0.113.10 1194", "")
	if _, err := parseProfile(path); err == nil || !strings.Contains(err.Error(), "TLS server name") {
		t.Fatalf("expected a TLS server name error, got %v", err)
	}
}

func TestDeriveTLSName(t *testing.T) {
	path, _, _ := writeTestProfile(t, "vpn02-par.riseup.net 1194", "")
	p, err := parseProfile(path)
	if err != nil {
		t.Fatal(err)
	}
	if p.TLSServerName != "vpn02-par" {
		t.Fatalf("unexpected derived name: %q", p.TLSServerName)
	}
}

func TestRejectControlWrap(t *testing.T) {
	path, _, _ := writeTestProfile(t, "203.0.113.10 1194", "# ouc-tls-server-name vpn02-par\ntls-crypt tls.key")
	if _, err := parseProfile(path); err == nil || !strings.Contains(err.Error(), "tls-crypt") {
		t.Fatalf("expected a tls-crypt error, got %v", err)
	}
}

func TestRejectMissingPrivateKey(t *testing.T) {
	path, _, cert := writeTestProfile(t, "203.0.113.10 1194", "# ouc-tls-server-name vpn02-par")
	if err := os.WriteFile(cert, []byte(testCA), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := parseProfile(path); err == nil || !strings.Contains(err.Error(), "private key") {
		t.Fatalf("expected a private key error, got %v", err)
	}
}

func TestParseListen(t *testing.T) {
	for _, value := range []string{"127.0.0.1:9070", "[::1]:9070"} {
		if _, _, err := parseListen(value); err != nil {
			t.Fatalf("%s: %v", value, err)
		}
	}
	for _, value := range []string{"9070", "127.0.0.1:0", "127.0.0.1:70000"} {
		if _, _, err := parseListen(value); err == nil {
			t.Fatalf("%s: expected an error", value)
		}
	}
}

func TestWritePrivateFileMode(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	if err := writePrivateFile(path, []byte("{}\n")); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Fatalf("unexpected mode: %o", info.Mode().Perm())
	}
}

func TestResolveSingBoxFromEnv(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "sing-box")
	if err := os.WriteFile(path, []byte("#!/bin/sh\necho 'sing-box version test'\necho 'Tags: with_openvpn'\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("OUC_SING_BOX_BIN", path)
	got, err := resolveSingBox("")
	if err != nil {
		t.Fatal(err)
	}
	if got != path {
		t.Fatalf("unexpected path: %q", got)
	}
	if err := checkSingBox(path); err != nil {
		t.Fatal(err)
	}
}

func TestCheckSingBoxRequiresOpenVPN(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "sing-box")
	if err := os.WriteFile(path, []byte("#!/bin/sh\necho 'sing-box version test'\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := checkSingBox(path); err == nil {
		t.Fatal("a sing-box build without the openvpn tag was accepted")
	}
}

func TestLogLevel(t *testing.T) {
	t.Setenv("OUC_RISEUP_LOG_LEVEL", "debug")
	if got := logLevel(); got != "debug" {
		t.Fatalf("unexpected level: %q", got)
	}
	t.Setenv("OUC_RISEUP_LOG_LEVEL", "verbose")
	if got := logLevel(); got != "info" {
		t.Fatalf("unexpected fallback: %q", got)
	}
}

func fakeSocksServer(t *testing.T, reply byte) (string, int, func()) {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				var greeting [3]byte
				if _, err := io.ReadFull(conn, greeting[:]); err != nil {
					return
				}
				if _, err := conn.Write([]byte{0x05, 0x00}); err != nil {
					return
				}
				var head [4]byte
				if _, err := io.ReadFull(conn, head[:]); err != nil {
					return
				}
				switch head[3] {
				case 0x01:
					_, _ = io.CopyN(io.Discard, conn, 4+2)
				case 0x04:
					_, _ = io.CopyN(io.Discard, conn, 16+2)
				case 0x03:
					var length [1]byte
					if _, err := io.ReadFull(conn, length[:]); err != nil {
						return
					}
					_, _ = io.CopyN(io.Discard, conn, int64(length[0])+2)
				}
				_, _ = conn.Write([]byte{0x05, reply, 0x00, 0x01, 0, 0, 0, 0, 0, 0})
			}(conn)
		}
	}()
	host, portText, err := net.SplitHostPort(listener.Addr().String())
	if err != nil {
		listener.Close()
		t.Fatal(err)
	}
	port, err := strconv.Atoi(portText)
	if err != nil {
		listener.Close()
		t.Fatal(err)
	}
	return host, port, func() { _ = listener.Close() }
}

func TestProbeSOCKSSuccess(t *testing.T) {
	host, port, stop := fakeSocksServer(t, 0x00)
	defer stop()
	if err := probeSOCKS(host, port, "1.1.1.1:443", 2*time.Second); err != nil {
		t.Fatal(err)
	}
}

func TestProbeSOCKSDomainTarget(t *testing.T) {
	host, port, stop := fakeSocksServer(t, 0x00)
	defer stop()
	if err := probeSOCKS(host, port, "example.com:443", 2*time.Second); err != nil {
		t.Fatal(err)
	}
}

func TestProbeSOCKSRefused(t *testing.T) {
	host, port, stop := fakeSocksServer(t, 0x05)
	defer stop()
	err := probeSOCKS(host, port, "1.1.1.1:443", 2*time.Second)
	if err == nil || !strings.Contains(err.Error(), "refused") {
		t.Fatalf("expected a refused CONNECT error, got %v", err)
	}
}

func TestSplitTarget(t *testing.T) {
	if host, port, err := splitTarget("1.1.1.1:443"); err != nil || host != "1.1.1.1" || port != 443 {
		t.Fatalf("unexpected target: %q %d %v", host, port, err)
	}
	for _, value := range []string{"1.1.1.1", "1.1.1.1:0", "1.1.1.1:70000"} {
		if _, _, err := splitTarget(value); err == nil {
			t.Fatalf("%s: expected an error", value)
		}
	}
}
