// Command ouc-riseup-proxy turns the OpenVPN profile written by ouc into a
// userspace sing-box configuration and then replaces itself with sing-box.
//
// The helper deliberately owns no packet parsing. sing-box provides the
// OpenVPN client endpoint, the internal network stack and the SOCKS5 inbound;
// this program only validates the profile, generates a narrow configuration
// and executes the pinned sing-box binary. It never needs root or a TUN
// device.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

var helperVersion = "2.7.2"

type profile struct {
	RemoteHost    string
	RemotePort    int
	Network       string
	CAPath        string
	CertPath      string
	KeyPath       string
	TLSServerName string
	TLSVersionMin string
	TLSCipher     string
	DataCiphers   []string
	Auth          string
	RemoteCertTLS string
	PingInterval  int
	PingRestart   int
	DNS           string
	Ignored       []string
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintf(os.Stderr, "ouc-riseup-proxy: %v\n", err)
		os.Exit(2)
	}
}

func run() error {
	var (
		configPath  string
		listen      string
		dns         string
		singBoxPath string
		check       bool
		printConfig bool
		showVersion bool
	)
	flag.StringVar(&configPath, "config", "", "OpenVPN profile written by ouc")
	flag.StringVar(&listen, "listen", "127.0.0.1:9070", "SOCKS5 listen address")
	flag.StringVar(&dns, "dns", "", "DNS hint; sing-box uses the resolver pushed by the gateway")
	flag.StringVar(&singBoxPath, "sing-box", "", "path to the sing-box binary")
	flag.BoolVar(&check, "check", false, "check the helper and sing-box, then exit")
	flag.BoolVar(&printConfig, "print-config", false, "print the generated sing-box JSON and exit")
	flag.BoolVar(&showVersion, "version", false, "print the helper version")
	flag.Parse()

	if showVersion {
		fmt.Println(helperVersion)
		return nil
	}

	singBox, err := resolveSingBox(singBoxPath)
	if err != nil {
		return err
	}
	if check && configPath == "" {
		return checkSingBox(singBox)
	}
	if configPath == "" {
		return errors.New("--config is required")
	}

	prof, err := parseProfile(configPath)
	if err != nil {
		return err
	}
	if dns != "" {
		if net.ParseIP(dns) == nil {
			return fmt.Errorf("--dns %q is not an IP address", dns)
		}
		prof.DNS = dns
	}
	host, port, err := parseListen(listen)
	if err != nil {
		return err
	}
	encoded, err := json.MarshalIndent(prof.singBoxConfig(host, port), "", "  ")
	if err != nil {
		return err
	}
	encoded = append(encoded, '\n')

	if printConfig {
		_, err = os.Stdout.Write(encoded)
		return err
	}
	if check {
		fmt.Printf("ok: %s\n", singBox)
		return nil
	}

	jsonPath := configPath + ".singbox.json"
	if err := writePrivateFile(jsonPath, encoded); err != nil {
		return fmt.Errorf("write %s: %w", jsonPath, err)
	}
	argv := []string{singBox, "run", "-c", jsonPath}
	return syscall.Exec(singBox, argv, os.Environ())
}

func resolveSingBox(explicit string) (string, error) {
	var candidates []string
	if explicit != "" {
		candidates = append(candidates, explicit)
	}
	for _, key := range []string{"OUC_SING_BOX_BIN", "SING_BOX_BIN"} {
		if value := os.Getenv(key); value != "" {
			candidates = append(candidates, value)
		}
	}
	if self, err := os.Executable(); err == nil {
		candidates = append(candidates, filepath.Join(filepath.Dir(self), "sing-box"))
	}
	if path, err := exec.LookPath("sing-box"); err == nil {
		candidates = append(candidates, path)
	}
	for _, candidate := range candidates {
		if candidate == "" {
			continue
		}
		abs, err := filepath.Abs(candidate)
		if err != nil {
			continue
		}
		info, err := os.Stat(abs)
		if err == nil && !info.IsDir() && info.Mode()&0o111 != 0 {
			return abs, nil
		}
	}
	return "", errors.New("sing-box not found; build it with helpers/riseup-proxy/build.sh or set OUC_SING_BOX_BIN")
}

func checkSingBox(path string) error {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, path, "version").CombinedOutput()
	if err != nil {
		return fmt.Errorf("sing-box is not runnable: %w: %s", err, strings.TrimSpace(string(out)))
	}
	text := string(out)
	// A default sing-box build rejects the openvpn-client endpoint only after
	// the tunnel has been configured, which would turn a missing build tag into
	// a confusing hop failure. Refuse it here instead.
	if !strings.Contains(text, "with_openvpn") {
		return fmt.Errorf("sing-box at %s was built without the openvpn tag; "+
			"rebuild with helpers/riseup-proxy/build.sh", path)
	}
	line := strings.TrimSpace(text)
	if newline := strings.IndexByte(line, '\n'); newline >= 0 {
		line = line[:newline]
	}
	fmt.Printf("ok: %s (%s, tags: with_openvpn)\n", path, line)
	return nil
}

func parseProfile(path string) (*profile, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	p := &profile{
		Network:       "udp",
		Auth:          "SHA512",
		RemoteCertTLS: "server",
		TLSVersionMin: "1.2",
		PingInterval:  10,
		PingRestart:   60,
	}
	base := filepath.Dir(path)
	remoteSeen := false

	for lineNo, raw := range strings.Split(string(data), "\n") {
		line := strings.TrimSpace(raw)
		if line == "" {
			continue
		}
		if strings.HasPrefix(line, "#") {
			fields := strings.Fields(strings.TrimPrefix(line, "#"))
			if len(fields) >= 2 && fields[0] == "ouc-tls-server-name" {
				p.TLSServerName = fields[1]
			}
			if len(fields) >= 2 && fields[0] == "ouc-dns" {
				p.DNS = fields[1]
			}
			continue
		}
		fields := strings.Fields(line)
		key := fields[0]
		args := fields[1:]

		switch key {
		case "client":
			// The profile is a client profile; no value to carry.
		case "dev":
			if len(args) != 1 || args[0] != "tun" {
				return nil, fmt.Errorf("line %d: only 'dev tun' is supported", lineNo+1)
			}
		case "dev-type":
			if len(args) != 1 || args[0] != "tun" {
				return nil, fmt.Errorf("line %d: only 'dev-type tun' is supported", lineNo+1)
			}
		case "proto":
			if len(args) != 1 || !validNetwork(args[0]) {
				return nil, fmt.Errorf("line %d: unsupported proto %q", lineNo+1, strings.Join(args, " "))
			}
			p.Network = args[0]
		case "remote":
			if remoteSeen {
				return nil, errors.New("multiple remote directives are not supported")
			}
			if len(args) < 2 || len(args) > 3 {
				return nil, fmt.Errorf("line %d: remote needs host and port", lineNo+1)
			}
			port, err := strconv.Atoi(args[1])
			if err != nil || port < 1 || port > 65535 {
				return nil, fmt.Errorf("line %d: invalid remote port %q", lineNo+1, args[1])
			}
			p.RemoteHost = args[0]
			p.RemotePort = port
			if len(args) == 3 {
				if !validNetwork(args[2]) {
					return nil, fmt.Errorf("line %d: unsupported remote proto %q", lineNo+1, args[2])
				}
				p.Network = args[2]
			}
			remoteSeen = true
		case "remote-random":
			return nil, errors.New("remote-random is not supported")
		case "ca":
			p.CAPath, err = profilePath(base, key, args)
			if err != nil {
				return nil, fmt.Errorf("line %d: %w", lineNo+1, err)
			}
		case "cert":
			p.CertPath, err = profilePath(base, key, args)
			if err != nil {
				return nil, fmt.Errorf("line %d: %w", lineNo+1, err)
			}
		case "key":
			p.KeyPath, err = profilePath(base, key, args)
			if err != nil {
				return nil, fmt.Errorf("line %d: %w", lineNo+1, err)
			}
		case "remote-cert-tls":
			if len(args) != 1 || args[0] != "server" {
				return nil, errors.New("remote-cert-tls must be 'server'")
			}
			p.RemoteCertTLS = "server"
		case "auth":
			if len(args) != 1 {
				return nil, fmt.Errorf("line %d: auth needs one value", lineNo+1)
			}
			p.Auth = strings.ToUpper(args[0])
		case "cipher":
			if len(args) != 1 {
				return nil, fmt.Errorf("line %d: cipher needs one value", lineNo+1)
			}
			if len(p.DataCiphers) == 0 {
				p.DataCiphers = []string{args[0]}
			}
		case "data-ciphers":
			ciphers := splitCiphers(args)
			if len(ciphers) == 0 {
				return nil, fmt.Errorf("line %d: data-ciphers needs at least one value", lineNo+1)
			}
			p.DataCiphers = ciphers
		case "tls-cipher":
			if len(args) == 0 {
				return nil, fmt.Errorf("line %d: tls-cipher needs a value", lineNo+1)
			}
			p.TLSCipher = strings.Join(args, ":")
		case "tls-version-min":
			if len(args) != 1 || (args[0] != "1.2" && args[0] != "1.3") {
				return nil, fmt.Errorf("line %d: tls-version-min must be 1.2 or 1.3", lineNo+1)
			}
			p.TLSVersionMin = args[0]
		case "ping":
			p.PingInterval, err = parseSeconds(args)
			if err != nil {
				return nil, fmt.Errorf("line %d: ping: %w", lineNo+1, err)
			}
		case "ping-restart":
			p.PingRestart, err = parseSeconds(args)
			if err != nil {
				return nil, fmt.Errorf("line %d: ping-restart: %w", lineNo+1, err)
			}
		case "route-nopull":
			p.Ignored = append(p.Ignored, key)
		case "nobind", "persist-key", "persist-tun", "auth-nocache", "verb",
			"topology", "ifconfig", "ifconfig-ipv6", "route", "route-gateway",
			"dhcp-option", "block-outside-dns", "socket-flags", "tun-mtu",
			"mssfix", "reneg-sec", "explicit-exit-notify", "resolv-retry",
			"connect-retry", "connect-timeout", "pull":
			// Harmless for the userspace path; sing-box either receives the
			// value from the server or does not need it.
		case "tls-auth", "tls-crypt", "tls-crypt-v2":
			return nil, fmt.Errorf("%s is not supported by the built-in helper", key)
		case "compress", "comp-lzo", "allow-compression", "fragment":
			return nil, fmt.Errorf("%s is not supported by the built-in helper", key)
		default:
			return nil, fmt.Errorf("line %d: unsupported directive %q", lineNo+1, key)
		}
	}

	if err := p.validate(); err != nil {
		return nil, err
	}
	return p, nil
}

func validNetwork(value string) bool {
	switch value {
	case "udp", "udp4", "udp6", "tcp", "tcp4", "tcp6":
		return true
	default:
		return false
	}
}

func profilePath(base, key string, args []string) (string, error) {
	if len(args) != 1 {
		return "", fmt.Errorf("%s needs one path", key)
	}
	path := args[0]
	if !filepath.IsAbs(path) {
		path = filepath.Join(base, path)
	}
	return filepath.Clean(path), nil
}

func splitCiphers(args []string) []string {
	var out []string
	for _, arg := range args {
		for _, part := range strings.Split(arg, ":") {
			part = strings.TrimSpace(part)
			if part != "" {
				out = append(out, part)
			}
		}
	}
	return out
}

func parseSeconds(args []string) (int, error) {
	if len(args) != 1 {
		return 0, errors.New("needs one value")
	}
	value := strings.TrimSuffix(args[0], "s")
	seconds, err := strconv.Atoi(value)
	if err != nil || seconds < 0 {
		return 0, fmt.Errorf("invalid seconds %q", args[0])
	}
	return seconds, nil
}

func (p *profile) validate() error {
	if p.RemoteHost == "" {
		return errors.New("profile has no remote directive")
	}
	if p.RemotePort < 1 || p.RemotePort > 65535 {
		return errors.New("profile has no valid remote port")
	}
	if p.CAPath == "" || p.CertPath == "" || p.KeyPath == "" {
		return errors.New("profile must set ca, cert and key")
	}
	ca, err := os.ReadFile(p.CAPath)
	if err != nil {
		return fmt.Errorf("read ca: %w", err)
	}
	if !bytes.Contains(ca, []byte("BEGIN CERTIFICATE")) {
		return errors.New("ca is not a PEM certificate")
	}
	cert, err := os.ReadFile(p.CertPath)
	if err != nil {
		return fmt.Errorf("read cert: %w", err)
	}
	if !bytes.Contains(cert, []byte("BEGIN CERTIFICATE")) {
		return errors.New("cert is not a PEM certificate")
	}
	key, err := os.ReadFile(p.KeyPath)
	if err != nil {
		return fmt.Errorf("read key: %w", err)
	}
	if !bytes.Contains(key, []byte("PRIVATE KEY")) {
		return errors.New("key is not a PEM private key")
	}
	if p.TLSServerName == "" && net.ParseIP(p.RemoteHost) == nil {
		p.TLSServerName = strings.Split(p.RemoteHost, ".")[0]
	}
	if p.TLSServerName == "" {
		return errors.New("TLS server name is required; add '# ouc-tls-server-name <gateway-short-name>' to the profile")
	}
	if strings.ContainsAny(p.TLSServerName, " \t\r\n") {
		return errors.New("TLS server name must not contain whitespace")
	}
	if len(p.DataCiphers) == 0 {
		p.DataCiphers = []string{"AES-256-GCM"}
	}
	if p.Auth == "" {
		p.Auth = "SHA512"
	}
	if p.PingInterval < 0 || p.PingRestart < 0 {
		return errors.New("ping values must not be negative")
	}
	return nil
}

func parseListen(value string) (string, int, error) {
	host, portText, err := net.SplitHostPort(value)
	if err != nil {
		return "", 0, fmt.Errorf("invalid --listen %q: %w", value, err)
	}
	if host == "" {
		host = "127.0.0.1"
	}
	port, err := strconv.Atoi(portText)
	if err != nil || port < 1 || port > 65535 {
		return "", 0, fmt.Errorf("invalid --listen port %q", portText)
	}
	return host, port, nil
}

func (p *profile) singBoxConfig(host string, port int) map[string]any {
	tls := map[string]any{
		"server_name":             p.TLSServerName,
		"certificate_path":        p.CAPath,
		"client_certificate_path": p.CertPath,
		"client_key_path":         p.KeyPath,
		"remote_certificate_tls":  p.RemoteCertTLS,
		"version_min":             p.TLSVersionMin,
	}
	if p.TLSCipher != "" {
		tls["cipher"] = p.TLSCipher
	}
	endpoint := map[string]any{
		"type":          "openvpn-client",
		"tag":           "riseup",
		"server":        p.RemoteHost,
		"server_port":   p.RemotePort,
		"network":       p.Network,
		"tls":           tls,
		"data_ciphers":  p.DataCiphers,
		"auth":          p.Auth,
		"ping_interval": fmt.Sprintf("%ds", p.PingInterval),
		"ping_restart":  fmt.Sprintf("%ds", p.PingRestart),
	}
	return map[string]any{
		"log": map[string]any{
			"level":     logLevel(),
			"timestamp": true,
		},
		"dns": map[string]any{
			"servers": []any{
				map[string]any{
					"type":                     "openvpn",
					"tag":                      "riseup-dns",
					"endpoint":                 "riseup",
					"accept_default_resolvers": true,
				},
			},
			"final": "riseup-dns",
		},
		"inbounds": []any{
			map[string]any{
				"type":        "socks",
				"tag":         "socks-in",
				"listen":      host,
				"listen_port": port,
			},
		},
		"endpoints": []any{endpoint},
		"outbounds": []any{
			map[string]any{"type": "direct", "tag": "direct"},
		},
		"route": map[string]any{
			"rules": []any{
				map[string]any{
					"inbound":  []string{"socks-in"},
					"outbound": "riseup",
				},
			},
			"final":                   "riseup",
			"default_domain_resolver": "riseup-dns",
		},
	}
}

func logLevel() string {
	level := strings.ToLower(strings.TrimSpace(os.Getenv("OUC_RISEUP_LOG_LEVEL")))
	switch level {
	case "trace", "debug", "info", "warn", "error", "fatal", "panic":
		return level
	default:
		return "info"
	}
}

func writePrivateFile(path string, data []byte) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, ".singbox-*.json")
	if err != nil {
		return err
	}
	name := tmp.Name()
	defer os.Remove(name)
	if err := tmp.Chmod(0o600); err != nil {
		tmp.Close()
		return err
	}
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(name, path)
}
