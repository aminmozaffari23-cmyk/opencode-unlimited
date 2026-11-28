# Bundled Riseup userspace proxy

`ouc` can use Riseup as its third egress backend without root, without
`/dev/net/tun` and without changing the host's routes. This directory contains
the helper that makes that possible:

* `main.go` — a small launcher that parses the OpenVPN profile written by
  `ouc`, rejects anything it cannot verify, writes a narrow sing-box
  configuration and `exec`s the pinned `sing-box` binary.
* `patches/sing-openvpn-strict-tls.patch` — makes the sing-openvpn client use
  Go's normal certificate and hostname verification instead of
  `InsecureSkipVerify`.
* `build.sh` — builds the launcher and sing-box from a pinned commit, or
  installs a checksum-pinned tarball.
* `Makefile` — convenience targets around `build.sh` and the Go tests.

Nothing here is a VPN implementation of its own. The data plane is
[sing-box](https://github.com/SagerNet/sing-box) with its `openvpn-client`
endpoint and its internal userspace network stack. The helper only generates
configuration and starts that binary as the current user.

## Why sing-box

The earlier prototype in `galang-rs/ovpn` is not safe to ship: it disables TLS
verification and fails open. `ooni/minivpn` is research code and also disables
Go's hostname check. `mysteriumnetwork/go-openvpn` wraps the C++ OpenVPN 3
library and expects a TUN device. sing-box is maintained, Go-based, runs in
userspace, and performs a real certificate-chain check.

sing-openvpn (the OpenVPN endpoint implementation used by sing-box) normally
sets `InsecureSkipVerify: true` and verifies the chain in a custom callback.
That is still a bypass of Go's hostname check. The patch in `patches/` removes
the bypass: it sets `ServerName` from the profile's TLS name and lets Go verify
the chain, the name and the validity window before the library's additional
OpenVPN checks run. A profile without a TLS name is rejected; there is no
fallback to unverified TLS.

## Build

Requirements: Go 1.21+, `git`, `patch`, and network access to fetch the pinned
sing-box source and Go modules. `CGO_ENABLED=0` is forced so the result is a
static binary that runs in minimal containers.

```sh
# Build the launcher and sing-box into ./bin
./build.sh

# Build into a specific prefix (the installer uses this)
./build.sh --prefix /usr/local/lib/opencode-unlimited/riseup-proxy

# Only one half, or force a rebuild
./build.sh --helper-only
./build.sh --sing-box-only --force

# Install a tarball instead of compiling. Both values are required.
./build.sh --prefix /some/prefix \
  --prebuilt https://example.invalid/ouc-riseup-proxy-linux-amd64.tar.gz \
  --sha256 <64-hex-digest>
```

The build cache defaults to
`${XDG_CACHE_HOME:-$HOME/.cache}/ouc/riseup-proxy` and can be moved with
`OUC_RISEUP_BUILD_CACHE`. The pinned versions are:

| Component | Pin |
| --- | --- |
| sing-box | commit `64417bc8e802367a2fb25edaddf6dee06bbed29c` |
| sing-openvpn | `v0.1.1-0.20261125120933-28a40b4ceb1f` |
| build tag | `with_openvpn` |

A build without `-tags with_openvpn` fails at startup with “OpenVPN is not
included in this build”. The script always adds the tag and checks that the
strict-TLS patch really removed `InsecureSkipVerify: true` before compiling.

## Runtime contract

The helper keeps the contract already used by `ouc`:

```sh
ouc-riseup-proxy --config <openvpn.conf> --listen <host:port> --dns <server>
```

It runs in the foreground, binds the SOCKS5 listener, and stays alive until it
receives a signal. If the tunnel fails, sing-box retries while proxied
connections fail closed; there is no direct fallback. `--check` validates that
an adjacent `sing-box` binary is runnable and reports the `with_openvpn` build
tag; a default sing-box build is rejected before a hop. `--print-config` prints
the generated sing-box JSON without starting anything. `OUC_SING_BOX_BIN` or
`SING_BOX_BIN` can point at a different sing-box binary; by default the helper
looks next to itself.

The generated configuration:

* uses the gateway IP and port from the profile (never re-resolves its own
  gateway through the tunnel),
* verifies the server certificate against the profile's CA and the short
  gateway name (`vpn02-par` for `vpn02-par.riseup.net`),
* sends all SOCKS5 traffic through the OpenVPN endpoint,
* uses the DNS resolver pushed by the gateway (`accept_default_resolvers`),
  not a hard-coded address,
* writes the JSON next to the profile with mode `0600`.

## Security notes

* No root, no setuid, no TUN device, no route or firewall changes.
* The helper never writes the client private key anywhere; it only passes the
  existing profile paths to sing-box.
* The generated JSON is private, and the profile itself is written by `ouc`
  with mode `0600`.
* The proxy is loopback-only by default. `ouc` refuses to trust a listener on
  its SOCKS port unless the pidfile names the process that owns the socket.
* `tls-crypt`, `tls-auth`, compression and multiple `remote` directives are
  rejected rather than approximated.
* Invalid or wrong-CA certificates abort the endpoint; the launcher does not
  retry without verification.

## Tests

```sh
go test ./...
python3 ../../tests/t108_riseup_proxy_helper.py
```

The Python test also checks the patch and build policy, and can install a
checksum-pinned prebuilt tarball without network access. The live leak check
is part of the qualification run and is recorded in `TEST_RESULTS.md`.

## Licensing

The launcher is part of opencode-unlimited. The binaries produced by
`build.sh` include GPL-3.0-or-later code from sing-box and sing-openvpn. See
`NOTICE` in this directory. Distributing a built binary requires making the
corresponding source available; the build script and the pinned upstream
commit are the source offer. sing-box also asks that derivative works not use
its name or imply association without consent; this helper is called
`ouc-riseup-proxy` and only invokes the upstream binary.
