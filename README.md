<div align="center">

# opencode-unlimited

**A controller that keeps `opencode` working when the free tier says stop.**

Rotate a Cloudflare WARP `/64`. When that pool is exhausted, hand the same
session to Psiphon. When Psiphon's regions are spent, hand it to Riseup —
automatically, verified, and without the conversation starting over.

[![Version](https://img.shields.io/badge/version-2.7.3-1f6feb?style=flat-square)](CHANGELOG.md)
[![Offline suite](https://img.shields.io/badge/offline%20suite-96%20passed%20%7C%200%20failed-2ea043?style=flat-square)](tests/run_tests.sh)
[![Riseup suite](https://img.shields.io/badge/Riseup%20suite-28%2F28-2ea043?style=flat-square)](tests/t107_riseup_backend.py)
[![Chaos](https://img.shields.io/badge/chaos-8%2F8%20recovered-2ea043?style=flat-square)](tests/chaos.sh)
[![Backends](https://img.shields.io/badge/backends-WARP%20%2B%20Psiphon%20%2B%20Riseup-8957e5?style=flat-square)](#how-the-three-engine-ladder-works)
[![Dependencies](https://img.shields.io/badge/dependencies-Python%203.8%2B%20stdlib%20only%20%C2%B7%20zero%20pip-0b7285?style=flat-square)](#requirements)
[![Environment](https://img.shields.io/badge/environment-Linux%20VM%20%C2%B7%20GitHub%20Codespaces%20%C2%B7%20Docker%20(see%20note)-57606a?style=flat-square)](#docker)

</div>

**Interactive TUI:** a disposable [four-turn live run](tests/lab3/evidence/43824245505/pingpong_4turn_live.json)
observed one real OpenCode process recall a token across WARP→Psiphon→WARP→Psiphon,
with kernel socket correlation, bridge byte counters and epoch drains. The
[reverse-lifecycle evidence](tests/lab3/evidence/43824245505/live_reverse_lifecycle.json)
also records TTL return, failed-WARP bounce and a duplicate-exit cache bust.
See [test results](TEST_RESULTS.md) for the setup and important limits.
Bridge telemetry is size-rotated and private by default; optional hostname
hashing and retention settings are described in the privacy note there.

**Riseup:** a disposable Codespace measured a real OpenVPN tunnel and userspace
SOCKS5 relay from host `4.155.45.98` to Riseup exit `51.159.198.48` in 4.15 s.
The same address was observed through both the HTTP bridge and the relay. See
[Riseup qualification](#riseup-qualification) for the exact command and limits.

---

> **What this is.** Free-tier model access is metered per source address. This
> controller rotates the address underneath a live `opencode` session and proves
> each move with a real request, so a quota wall costs you seconds instead of
> your conversation. It is a queue-jumping tool, not a security product: read
> [Honest limitations](#honest-limitations) before trusting it with anything.

> **What is measured, and what is not.** Everything below marked *measured*
> comes from a command that ran on a disposable root machine, with the
> transcript in this repository's evidence files. Everything marked *offline*
> is reproducible here with fakes. Where a claim still needs a live run, it
> says so — this README does not get to be more confident than its evidence.

## Table of contents

- [What it does](#what-it-does)
- [Requirements](#requirements)
- [Quickstart](#quickstart)
  - [Proxy mode (Codespaces, containers, unprivileged)](#proxy-mode-codespaces-containers-unprivileged)
  - [Tunnel mode (a real Linux VM)](#tunnel-mode-a-real-linux-vm)
- [How the three-engine ladder works](#how-the-three-engine-ladder-works)
  - [Escalation and return](#escalation-and-return)
  - [The Riseup backend](#the-riseup-backend)
  - [Rotation is not a restart](#rotation-is-not-a-restart)
- [The HTTP↔SOCKS5 bridge](#the-httpsocks5-bridge)
- [The leak guard](#the-leak-guard)
- [Chaos & resilience verification](#chaos--resilience-verification)
- [CLI reference](#cli-reference)
- [Configuration](#configuration)
  - [Core ladder settings](#core-ladder-settings)
  - [Riseup settings](#riseup-settings)
- [Docker](#docker)
- [Honest limitations](#honest-limitations)
- [Evidence](#evidence)
- [Release notes](#release-notes)

## What it does

`opencode`'s free models answer as long as the source address has allowance.
When it runs out, the client prints a wall and stops. `ouc` (the controller in
`ouc.py`) sits beside it and does six things:

1. **Watches** opencode's own log for the wall — incrementally, idempotently, and
   without ever mistaking an INFO line for an error.
2. **Rotates** the address the provider sees: a new WARP `/64` first, then a
   Psiphon `/32` from another country when WARP's pool is spent, then a Riseup
   IPv4 exit when Psiphon's regions are exhausted or cannot carry traffic.
3. **Verifies** every move with a genuine model request. A changed IP is not
   evidence; a completed reply is.
4. **Blacklists** the address it just burned, so the ladder never hands you the
   same wall twice.
5. **Keeps the session** — the same `opencode` session id, resumed on the new
   address.
6. **Keeps one stable dial-out address** — `opencode` always talks to the local
   HTTP bridge, while the bridge follows the active backend underneath it.

The controller is one file of Python standard library. The engines themselves
are optional external binaries: `warp-cli`, `psiphon-tunnel-core`, and OpenVPN
for Riseup. There are no pip installs, no daemon framework, and no telemetry.

## Requirements

| | |
|---|---|
| **Runtime** | Python **3.8+**, standard library only |
| **Optional engines** | `warp-cli` (Cloudflare WARP), `psiphon-tunnel-core`, `openvpn` (Riseup TUN mode), the bundled userspace Riseup proxy (proxy mode), `opencode` |
| **Privileges** | `root` for tunnel mode (iptables, TUN) and for Riseup TUN mode (TUN, `SO_BINDTODEVICE`); none for WARP/Psiphon proxy mode or the bundled Riseup userspace proxy |
| **Platform** | Linux. Verified on Ubuntu 22.04/24.04 VMs and GitHub Codespaces |
| **Riseup account** | None. Riseup issues an anonymous client certificate through its public API |

Riseup is optional. TUN mode needs `openvpn`, root, and `/dev/net/tun`; proxy
mode uses the bundled userspace helper and needs no root or TUN device. If
neither is present, `ouc doctor` reports Riseup as unavailable and the ladder
stops at Psiphon. The installer can add the distro OpenVPN package with
`--with-openvpn`. It builds the userspace helper when a Go toolchain is
available (or installs a prebuilt pair from `helpers/riseup-proxy/bin`), and
skips it with `--without-riseup-proxy`.

## Quickstart

```bash
git clone https://github.com/aminmozaffari23-cmyk/opencode-unlimited
cd opencode-unlimited

sudo ./install.sh --with-openvpn   # tunnel mode, WARP + Psiphon + Riseup
sudo ./install.sh --proxy          # proxy mode, WARP + Psiphon + Riseup userspace
```

Add `--with-openvpn` to a proxy install only if the host also has root and a
usable `/dev/net/tun`; Riseup TUN mode creates its own device and does not run
inside an unprivileged proxy-only container. On a host without a TUN device the
installer builds the bundled userspace helper and persists
`OUC_RISEUP_MODE=proxy` automatically. See [Riseup proxy
mode](#riseup-proxy-mode-unprivileged-built-in-helper).

### Proxy mode (Codespaces, containers, unprivileged)

For machines with no TUN device. WARP is put in SOCKS5 mode on `127.0.0.1:40000`;
`ouc bridge` presents the active backend as an HTTP proxy on `127.0.0.1:8080`.

```bash
export HTTPS_PROXY=http://127.0.0.1:8080
ouc hop                        # follow the ladder: WARP → Psiphon → Riseup
ouc hop --backend riseup       # force the third rung for one rotation
ouc run -- "your message"      # one call; on a wall, rotate and continue
ouc status                     # what is carrying traffic, and what just happened
```

`HTTPS_PROXY` **never changes**. That is the point of the bridge: the backend can
be swapped underneath a running task.

### Tunnel mode (a real Linux VM)

WARP creates a TUN device, `ouc` pins `opencode.ai` to IPv6 so the free-tier
meter sees the tunnel's `/64` rather than a shared IPv4 NAT, and `OUC_LEAKGUARD`
drops traffic that would escape outside the tunnel.

```bash
sudo ouc start                 # supervisor: watches the log, repairs, rotates
ouc status
sudo ouc hop                   # rotate now
sudo ouc hop --backend riseup  # exercise the Riseup third rung
sudo ouc pin on                # pin opencode.ai to the tunnel's IPv6
sudo ouc rescue                # force a working network, whatever the state
```

## How the three-engine ladder works

```
                        ┌──────────────────────────────────────────────┐
                        │  opencode  (one address, all day long)       │
                        │  HTTPS_PROXY=http://127.0.0.1:8080           │
                        └───────────────────┬──────────────────────────┘
                                            │  HTTP CONNECT
                        ┌───────────────────▼──────────────────────────┐
                        │  ouc bridge  127.0.0.1:8080                  │
                        │  follows state.json on change (0.2 s tick)   │
                        └───────────────────┬──────────────────────────┘
                                            │
             ┌──────────────────────────────┼──────────────────────────────┐
             │                              │                              │
  ┌──────────▼───────────┐       ┌──────────▼───────────┐       ┌──────────▼───────────┐
  │ ENGINE 1 · WARP      │       │ ENGINE 2 · PSIPHON   │       │ ENGINE 3 · RISEUP    │
  │ primary              │       │ second rung          │       │ third rung           │
  │ Cloudflare /64       │       │ tunnel-core /32      │       │ TUN or userspace     │
  │ SOCKS5 :40000        │       │ SOCKS5 :9060         │       │ SOCKS5 :9070         │
  │ warp-cli rotate      │       │ region round-robin   │       │ gateway cycling      │
  └──────────┬───────────┘       └──────────┬───────────┘       └──────────┬───────────┘
             │                              │                              │
             └──────────────────────────────┼──────────────────────────────┘
                                            │
                        ┌───────────────────▼──────────────────────────┐
                        │  ESCALATION LADDER                           │
                        │  WARP → Psiphon → Riseup                     │
                        │  one owner for hop/run/resume/agent/repair   │
                        └───────────────────┬──────────────────────────┘
                                            │
                        ┌───────────────────▼──────────────────────────┐
                        │  VERIFICATION                                │
                        │  a real completion, not a ping               │
                        │  wall → rotate · quota ok → send             │
                        └───────────────────┬──────────────────────────┘
                                            │
                        ┌───────────────────▼──────────────────────────┐
                        │  UNIFIED BLACKLIST                           │
                        │  /64, /32 and Riseup exits                   │
                        │  never the host's own address                │
                        └──────────────────────────────────────────────┘
```

### Escalation and return

**Escalation.** Each failed WARP candidate counts toward
`OUC_WARP_FALLBACK_THRESHOLD` (default **5**). At the threshold — or when
`warp-cli` is absent — the controller escalates to Psiphon *inside the same
call*. If Psiphon cannot produce a working exit, the next rung is Riseup when
its engine is available (OpenVPN in TUN mode or a configured helper in proxy
mode). If every Psiphon region has been cycled, the controller
probes WARP once more before trying Riseup, so a recovered WARP pool is not
skipped. No human, no second command.

**Return.** `fallback_activated_at` is recorded. Once the blacklist TTL (4 h)
has elapsed, or the active fallback's cycle is complete, the next rotation
probes the earlier rung again. A completed Riseup cycle returns to WARP; a
completed Psiphon cycle probes WARP once and, if WARP still fails, moves to
Riseup rather than repeating the same regions. Fallbacks are the overflow, not
the default.

### The Riseup backend

Riseup is a real, anonymous VPN provider. It publishes 16 OpenVPN gateways and
issues a client certificate without an account, so it needs no provider SDK and
no login. `ouc` implements it as a host-mode tunnel:

- OpenVPN runs with `--route-nopull`, so WARP's routing table is left alone.
- A root-owned `ouc riseup-socks` relay binds every outbound socket to the
  `ouc-riseup` device and its assigned IPv4 address. DNS goes through the
  tunnel's resolver (`10.41.0.1`), not the host resolver.
- No network namespace and no policy-routing rules are required.
- The relay listens on `127.0.0.1:9070` by default; `active_socks_host` in
  `state.json` lets the bridge reach it even when it is bound elsewhere.
- Gateways are cycled on failure. `riseup_gateway`, `riseup_gateway_ip`,
  `riseup_gateway_port`, and `riseup_rotations` are recorded in state.

Riseup exits are IPv4. When Riseup carries traffic, the IPv6 `/etc/hosts` pin is
lifted so `opencode` does not send requests to an address the tunnel cannot
carry. The pin is restored when WARP returns.

### Riseup proxy mode (unprivileged, built-in helper)

Riseup does not publish a SOCKS5 or HTTP endpoint. Its service document
advertises only `openvpn` and `obfs4`, and its OpenVPN profile sets
`openvpn_configuration.dev = "tun"`. Stock OpenVPN cannot expose an inbound
proxy: `--socks-proxy` and `--http-proxy` are outbound client options, and
`--dev null` is a test device, not a userspace network stack. The historical
backend is therefore host-mode OpenVPN with a TUN device and root.

Proxy mode uses the helper in [`helpers/riseup-proxy`](helpers/riseup-proxy):
a small Go launcher for sing-box with its `openvpn-client` endpoint. It runs
entirely in userspace — no root, no `/dev/net/tun`, no route or firewall
changes. The helper parses the profile written by `ouc`, writes a narrow
sing-box configuration, and `exec`s the pinned binary.

```bash
# install.sh builds it when Go 1.21+ (plus git and patch) is available
sudo ./install.sh

# or build it explicitly from a checkout
./helpers/riseup-proxy/build.sh

# fully unprivileged use: controller, bridge and helper all run as you
export OUC_RISEUP_MODE=proxy
ouc start --portable
ouc hop --backend riseup           # no sudo, no TUN, no host-mode OpenVPN
```

`OUC_RISEUP_PROXY_BIN` still replaces the bundled launcher with an
operator-supplied helper that implements the same contract. The built-in
helper is the default; the override is an escape hatch, not a requirement.

`ouc` fetches the anonymous certificate, CA, and gateway document, writes the
profile to `$OUC_STATE_DIR/riseup/openvpn.conf`, and starts the helper in the
foreground with:

```text
<helper> --config <openvpn.conf> --listen 127.0.0.1:9070 --dns <hint>
```

The helper contract is:

- Read the generated OpenVPN profile (`remote`, `proto`, `ca`, `cert`, `key`,
  and the `# ouc-tls-server-name` hint) and establish the tunnel in userspace.
  Do not create a TUN device.
- Verify the gateway certificate against the configured CA with hostname and
  validity checking. Never continue after a verification failure.
- Bind a SOCKS5 listener on `--listen` and send all proxied traffic through the
  tunnel. The bundled helper uses the DNS resolver pushed by the gateway; the
  `--dns` value is only a hint for external helpers.
- Stay in the foreground and log to stdout/stderr. A failed tunnel must never
  fall back to direct egress: sing-box keeps the SOCKS listener open while it
  retries, so proxied connections fail closed until the tunnel recovers.
  `ouc` supervises the process, rotates it on exit, and refuses to trust a
  SOCKS port owned by a different PID.

In proxy mode `ouc` skips the `riseup-socks` relay (the helper owns the SOCKS
port), performs no root check for the Riseup engine, and uses the owner-scoped
`proxy` guard dialect when the kill switch is enabled. The helper runs as the
account that starts it, so it needs no privileged port and installs no firewall
rule. On a host without a TUN device, `install.sh` builds the helper and makes
`proxy` the persisted Riseup mode; root installations keep `tun` unless the
operator chooses otherwise.

#### Strict TLS

sing-openvpn normally sets `InsecureSkipVerify: true` and performs its own
chain check in a callback. That still bypasses Go's hostname verification. The
patch in `helpers/riseup-proxy/patches/` removes the bypass, sets
`ServerName` from the profile's TLS name, and rejects a profile that has no
name. Go then verifies the chain, the certificate name and the validity window
before the library's additional OpenVPN checks run. There is no fail-open path
and no `InsecureSkipVerify` in the built dependency.

Riseup's gateway certificate is issued for the short node name
(`vpn02-par`), not the public DNS name (`vpn02-par.riseup.net`). `ouc` derives
that short name from the gateway host and writes it into the profile as
`# ouc-tls-server-name`; `OUC_RISEUP_TLS_SERVER_NAME` overrides it.

The earlier `galang-rs/ovpn` prototype is still rejected: it sets
`InsecureSkipVerify: true` and its CA callback logs the verification error and
returns `nil` ("continuing anyway"). A malicious or misissued gateway
certificate would be accepted. The bundled engine exists because a maintained
implementation can do this without that trade-off.

#### Building and third-party code

`build.sh` pins sing-box commit
`64417bc8e802367a2fb25edaddf6dee06bbed29c` and sing-openvpn
`v0.1.1-0.20261125120933-28a40b4ceb1f`, builds with `-tags with_openvpn`,
forces `CGO_ENABLED=0`, and checks that the strict-TLS patch really removed
`InsecureSkipVerify: true`. A checksum-pinned tarball can be installed instead:

```bash
./helpers/riseup-proxy/build.sh --prefix /some/prefix \
  --prebuilt https://example.invalid/ouc-riseup-proxy-linux-amd64.tar.gz \
  --sha256 <64-hex-digest>
```

Both sing-box and sing-openvpn are GPL-3.0-or-later; sing-box also asks that
derivative works not use its name or imply association. See
[`helpers/riseup-proxy/NOTICE`](helpers/riseup-proxy/NOTICE) for the source
offer and the exact pins. The helper rejects `tls-crypt`, `tls-auth`,
compression and multiple `remote` directives rather than approximating them.

Live qualification with the bundled binary: the tunnel established to Riseup
gateway `51.159.197.108:1194`, `https://api64.ipify.org` returned
`51.159.198.48` through SOCKS5 while the host's direct egress was
`2a09:bac1:76c0:830::2e9:a7`, DNS was resolved through the pushed
`10.42.0.1`, and a wrong CA was rejected with
`x509: certificate signed by unknown authority`. No root or TUN device was
used.

### Rotation is not a restart

Psiphon keeps one persistent datastore (so the next tunnel forms in seconds),
always sets `DisableReplay: true` (a replay lands on the same exit), advances
`EgressRegion` round-robin, and waits for the real `Tunnels {"count":1}` notice.
`SIGUSR2` is never used: in the console client it dumps profiles and moves
nothing. Riseup stops the previous OpenVPN process and relay, starts the next
gateway, and only then points the bridge at the new route.

## The HTTP↔SOCKS5 bridge

`opencode` speaks HTTP proxy; all three engines speak SOCKS5. The bridge converts
and — crucially — **follows `active_socks_host` and `active_socks_port` in
`state.json` as they change**:

```
backend switch (WARP :40000 → Psiphon :9060 → Riseup :9070)
   └─ opencode keeps using http://127.0.0.1:8080
      └─ the next connection goes out the new engine
```

A 0.2 s watcher reconciles in-flight tunnels; the state file's inode, size and
mtime signature avoid a JSON parse on every connection. Each verified route
change increments `route_generation`. The bridge epoch is
`(route_generation, backend, host, port)`, so a mere `hops` or `current` refresh
does not drain healthy same-port tunnels, while a real rotation still cuts over
cleanly. A mid-task fallback therefore needs no restart, no re-exported
environment, and no lost conversation.

## The leak guard

The engines leak in different ways, so `OUC_LEAKGUARD` has three dialects plus
an explicit off state. The dialect is recorded in `state.json` (`guard_mode`)
and printed by `ouc status`.

| Mode | When | What it does |
| --- | --- | --- |
| `tunnel` | WARP carries traffic | Allows only the TUN interface, loopback, RFC1918, and Cloudflare's endpoints; drops the rest |
| `proxy` | Psiphon or a userspace Riseup engine carries traffic | Scopes egress **by owner**: the account that runs opencode may reach loopback (the bridge) and DNS, nothing else. The proxy engine and the daemon keep working |
| `riseup` | Riseup TUN mode carries traffic | Allows the `ouc-riseup` device and its gateway; drops other egress. WARP's TUN and routes are left untouched |
| `off` | nobody is carrying traffic | Explicitly lifted, with the reason recorded — never silently |

Why this needed fixing: a TUN-shaped guard `DROP`s everything that is not on the
TUN device, but Psiphon is a **userspace** SOCKS5 process dialling out over the
host's own interface. Re-arming the tunnel rules during a fallback kills its
relays — a deadlock. Conversely, leaving the IPv6 `/etc/hosts` pin in place while
Psiphon (IPv4-only) or Riseup (IPv4-only) carries traffic sends opencode down a
path with no exit. Both transitions are handled and covered by `t89`, `t95`, and
`t107`.

In Riseup proxy mode the owner-scoped dialect drops traffic from
`OUC_TARGET_UID`, so the helper must run under a different UID from the managed
`opencode` account. The installed supervisor starts it as root; a portable
unprivileged deployment disables the kill switch instead, so there is no owner
rule to trip over.

## Chaos & resilience verification

Every row is a test in `tests/run_tests.sh`. The WARP/Psiphon rows were re-run
against the real binaries on a disposable Codespace; the Riseup rows are
offline tests plus one live tunnel/relay check, not a multi-gateway live soak.

| # | Attack | Expected behaviour | Offline suite |
| --- | --- | --- | --- |
| 1 | `kill -9` the tunnel and the bridge | next supervisor tick respawns both; traffic flows again | `t84` |
| 2 | Squatter binds the SOCKS or bridge port | refuse, name the owning pid, never route into it | `t85` |
| 3 | Corrupt `state.json`, bogus PIDs, stale locks | self-heal, zero tracebacks, state rebuilt valid | `t83` |
| 4 | Five simultaneous `hop`s | `flock` serialises; exactly one tunnel + one bridge survive | `t86` |
| 5 | Two burned regions in a row | skip them by name, stay inside `OUC_ROTATION_TIMEOUT`, never spin | `t87` |
| 6 | 40 random CLI calls during a rotation | no crash, no starvation, no torn writes | `t88` |
| — | Tunnel mode ⇄ Psiphon guard handover | no deadlock, pin lifted, guard dialect recorded, `rescue` restores baseline | `t89` |
| — | A rotation holds the lock while the daemon wants to resume | the daemon's child waits it out; a foreground command still answers instantly | `t90` |
| — | Every Psiphon region is out of quota at once | failure reported, loop bounded, tunnel stopped, backend state honest | `t91` |
| — | Psiphon's first launch is still fetching its server list | one retry of the same region with a longer budget; regions are not burned | `t92` |
| — | A killed tunnel leaves a stale pidfile | `ouc stop` still finds and reaps it | `t93` |
| — | The daemon spawns its own continuation | it verifies with a real model instead of refusing for lack of one | `t94` |
| — | A bridge is asked to listen on port 0 | refused: an ephemeral port cannot be found, stopped or attributed | `t96` |
| — | A foreground `hop` outlives its caller | `ouc stop` reaps it, releases the rotation lock, and says what it stopped | `t97` |
| — | Tunnel mode falls back to Psiphon | WARP's TUN is taken down via `mode proxy` (resolver kept), pin lifted before the probe, opencode handed the bridge, full tunnel guard re-armed on return; a failed fallback leaves WARP up | `t95` |
| — | Riseup gateway fails or cycles | next gateway is tried; state records the gateway; a failed rotation tears down OpenVPN and the relay and restores the prior route | `t107` |
| — | Riseup proxy mode with the bundled helper | no root, no openvpn, no TUN; a portable user-level supervisor completes the hop with no sudo; the helper owns the SOCKS port; no relay is spawned; the profile is userspace-shaped; status and doctor report proxy mode and the strict TLS name | `t107`, `t108` |
| — | The bundled helper is built without the OpenVPN tag or with a wrong certificate | the build is refused, and an invalid CA aborts the endpoint instead of falling back to direct egress | `t108`, live check |
| — | Riseup relay receives a hostname target | ATYP=3 is decoded and forwarded; numeric and domain-name round-trips both work | `t107` |
| — | Psiphon hands over to Riseup, or Riseup returns to WARP | the old fallback is stopped, the bridge is repointed, and the old tunnel does not keep its SOCKS port | `t107` |

The WARP/Psiphon live half of this table is run by
`.github/workflows/live-verify.yml` on a disposable root runner (real
`iptables`, real `warp-cli`, real `psiphon-tunnel-core`); the job uploads its
evidence JSON as an artifact rather than asserting success in prose. The Riseup
live check was a one-off disposable Codespace run, not part of that workflow.
Rows 1–6 live results are whatever that run measured, not what this table
hopes.

## CLI reference

| Command | What it does |
| --- | --- |
| `ouc install` / `uninstall` | Install the supervisor (systemd or portable) / remove everything it created |
| `ouc start` / `stop` | Start or stop the supervisor. `stop` also removes the kill-switch, the bridge, the Psiphon tunnel and the Riseup tunnel/relay |
| `ouc status [--json]` | Supervisor, tunnel, egress, block, active backend, Riseup gateway, guard dialect, pin, blacklist, last error |
| `ouc hop [--backend warp\|psiphon\|riseup] [--wait N]` | Rotate now, following the ladder (or force one engine) |
| `ouc run -- "<message>"` | Run opencode; on a wall, rotate and continue the same session |
| `ouc resume [-s ses_…]` | Continue the last (or named) session on a working block |
| `ouc agent` | Work through a task list for hours: journal, guardrails, budgets, honest stop |
| `ouc verify [-m model]` | One real request; reports whether the *current block* still answers |
| `ouc repair` | Repair the tunnel and re-arm the firewall |
| `ouc rescue` | Force a working network from any state: guard gone, pin gone, bridge stopped, back on WARP |
| `ouc pin on\|off\|status` | Control the IPv6 `/etc/hosts` pin |
| `ouc killswitch on\|off\|status` | Control `OUC_LEAKGUARD` (`off` also removes the pin) |
| `ouc bridge --listen … [--socks …\|--dynamic]` | Run the HTTP→SOCKS5 bridge |
| `ouc riseup-socks --listen … --iface … --tun-ip … [--dns …]` | Internal root-owned SOCKS5 relay used by Riseup TUN mode; started automatically. Proxy mode uses the helper instead |
| `ouc doctor` | Health check for WARP, Psiphon and Riseup |
| `ouc config` | Effective configuration as JSON |
| `ouc scan-once` / `lane` / `supervise` / `watchdog` | One detection pass / launch with the pin / run the loop / cron restart guard |

## Configuration

Environment always wins over `config.json`. The ones that matter for the ladder:

### Core ladder settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `OUC_BACKEND_MODE` | `auto` | `auto` follows the ladder · `warp` · `psiphon` · `riseup` pins one engine |
| `OUC_WARP_FALLBACK_THRESHOLD` | `5` | Failed WARP candidates before escalating |
| `OUC_WARP_MODE` | `warp` | `warp` (TUN) or `proxy` (SOCKS5 on `127.0.0.1`) |
| `OUC_PROXY_SOCKS_PORT` | `40000` | WARP's SOCKS5 port |
| `OUC_PROXY_HTTP_PORT` | `8080` | The bridge's listen port (opencode's proxy) |
| `OUC_PSIPHON_BIN` | auto-detected | `psiphon-tunnel-core` path |
| `OUC_PSIPHON_REGIONS` | `US,DE,NL,CA,GB,FR,JP,SG,CH,AT,SE` | Round-robin region list |
| `OUC_PSIPHON_SOCKS_PORT` | `9060` | Psiphon's SOCKS5 port |
| `OUC_PSIPHON_HTTP_PORT` | `9061` | Psiphon's own HTTP port (unused by opencode) |
| `OUC_PSIPHON_START_WAIT` | `45` | Seconds to wait for `Tunnels {"count":1}` |
| `OUC_PSIPHON_CONFIG_SEED` | — | Extra JSON for the generated `psiphon.config` |
| `OUC_AUTO_RESUME` | `0` | `1` lets the supervisor continue the session itself after a wall clears |
| `OUC_AUTO_RESUME_WINDOW` | `900` | Seconds after a wall during which that continuation may still start |
| `OUC_WAIT_FOR_RECOVERY` | `0` | Seconds a managed command waits for a foreign rotation instead of refusing |
| `OUC_ROTATION_TIMEOUT` | `45` | Hard budget for one rotation (never an infinite loop) |
| `OUC_ROTATION_MODE` | `auto` | `keys` (fast) · `register` (different pool) · `auto` (both) |
| `OUC_BLACKLIST_TTL` | `14400` | Seconds a burned block stays burned (4 h) |
| `OUC_MIN_ROTATE_GAP` / `OUC_ROTATE_GAP_JITTER` | `15` / `5` | Deliberate spacing between rotations |
| `OUC_PIN` / `OUC_PIN_AAAA` | on / — | IPv6 pin, and a fixed AAAA list (offline/testing) |
| `OUC_DISABLE_KILL_SWITCH` | `0` | `1` never arms the guard |
| `OUC_TARGET_HOME` / `OUC_TARGET_UID` | — | Which account runs opencode (the proxy guard's scope) |
| `OUC_VERIFY_TIMEOUT` | `120` | Budget for the verifying request |
| `OUC_STATE_DIR` | `/var/lib/opencode-unlimited` | State, locks, pidfiles, logs |
| `OUC_HTTP_PROXY` / `OUC_PROBE_URL` / `OUC_PROBE_CMD` | — | Overrides for the proxy address and the egress probe |

### Riseup settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `OUC_RISEUP_MODE` | root: `tun` · unprivileged: `proxy` | `tun` = host-mode OpenVPN + root relay · `proxy` = bundled userspace engine (or `OUC_RISEUP_PROXY_BIN`) |
| `OUC_RISEUP_BIN` | auto-detected | `openvpn` binary path (TUN mode) |
| `OUC_RISEUP_PROXY_BIN` | bundled helper | Override the userspace OpenVPN-to-SOCKS5 helper |
| `OUC_RISEUP_TLS_SERVER_NAME` | derived from gateway host | Certificate name used for strict TLS (for example `vpn02-par`) |
| `OUC_RISEUP_IFACE` | `ouc-riseup` | TUN device created by OpenVPN (TUN mode) |
| `OUC_RISEUP_SOCKS_HOST` | `127.0.0.1` | Relay or helper listen host; mirrored into `active_socks_host` |
| `OUC_RISEUP_SOCKS_PORT` | `9070` | SOCKS5 port owned by the relay (TUN) or helper (proxy) |
| `OUC_RISEUP_START_WAIT` | `45` | Seconds to wait for the TUN device or the helper's SOCKS listener |
| `OUC_RISEUP_GATEWAY` | — | Restrict to a gateway host, IP, or location |
| `OUC_RISEUP_REGION` | — | Restrict gateways by location substring |
| `OUC_RISEUP_DNS` | `10.41.0.1` | TUN-mode resolver; the proxy uses the resolver pushed by the gateway |
| `OUC_RISEUP_REFRESH` | `86400` | Seconds before the gateway document is refreshed |
| `OUC_RISEUP_EIP_FILE` | — | Offline/air-gapped gateway document instead of the API |
| `OUC_RISEUP_CERT_FILE` | — | Offline/air-gapped client key+certificate bundle |
| `OUC_RISEUP_CA_FILE` | — | Offline/air-gapped CA certificate |
| `OUC_RISEUP_SOCKS_BIN` | — | Override the relay binary (testing/custom builds) |

`OUC_RISEUP_TUN_IP` and `OUC_RISEUP_SKIP_TUN_CHECK` are test seams for the
offline suite; production use should let OpenVPN assign the address. Run
`ouc config` for the full list, including the agent budgets
(`OUC_MAX_HOURS`, `OUC_MAX_WALLS`, `OUC_MAX_ROTATIONS`, stall and recycle knobs).

## Docker

There is **no Dockerfile in this repository and no container test in this
matrix** — the badge says "(see note)" for that reason. What a container needs,
if you build one:

* `--cap-add NET_ADMIN` and `--device /dev/net/tun` for **tunnel mode**
  (iptables + TUN). Without them the guard cannot arm and `ouc` will say so
  rather than pretend.
* **Proxy mode** for WARP and Psiphon needs neither: `ouc bridge` on
  `127.0.0.1:8080` and WARP in SOCKS5 mode work unprivileged, which is how the
  Codespaces runs in this repository were done.
* **Riseup TUN mode** needs `openvpn`, root, and `/dev/net/tun` even when WARP
  is in proxy mode, because it creates its own TUN device and a root-owned
  relay. **Riseup proxy mode** needs no root or TUN; it uses the bundled
  userspace helper. The installer builds it when Go is available, so an
  unprivileged proxy-only container can use the third rung without host-mode
  OpenVPN.
* `state.json`, locks and pidfiles live in `OUC_STATE_DIR`; mount it if you want
  the blacklist to survive a container restart.

## Honest limitations

1. **The free tier is metered per address, and the allowance is small.** Rotating
   gets a new bucket, not a bigger one. A run that spends several model calls per
   rotation will burn blocks faster than the ladder can replace them. Measured:
   ~4 calls per round exhausted a fresh `/32` mid-round, and at one point all four
   free models were walled from the same WARP address.
2. **Proxy mode's guard scope is the managed account, not the machine.** In
   `proxy` mode the guard blocks *that account's* direct egress; it does not
   sandbox other users or root. Enforcing that would mean a namespace or a
   dedicated uid for the tunnel, which this version does not create.
3. **A wall that arrives while Psiphon is carrying traffic** was measured live,
   but against an *injected* wall event (the exact line opencode writes) plus
   real rotations — not against a genuine multi-hour wall storm.
   That run produced the most useful result in this project's history: the
   supervisor rotated unattended, and then its own auto-resume child was
   refused by the rotation lock it had just taken, so the continuation was
   dropped while the log claimed recovery. `v2.6.1` fixes exactly that (see
   [release notes](#release-notes)); the fix is pinned by four pytest cases but
   its live re-run is still owed.
4. **The 10-hour soak was not run.** Longest continuous live session so far:
   ~4 h wall-clock, 20 rotations, 17 of them on Psiphon.
5. **Stacked transports are acknowledged.** WARP over a host that itself sits
   behind a cloud NAT is what the Codespace tests are; enterprise middleboxes
   that fingerprint the tunnel are not covered.
6. **`ouc hop` must run as root in tunnel mode** (iptables). The unprivileged
   path writes a request file for the supervisor to pick up.
7. **Psiphon's bootstrap values are public constants shipped in every client.**
   They are not secrets and they are not a licence to abuse a provider's free
   tier. You are responsible for the terms you accept.
8. **Riseup TUN mode depends on OpenVPN, root, and a usable TUN device.** The
   controller detects `openvpn` but does not install it by default;
   `--with-openvpn` opts into the distro package. Without all three, the ladder
   uses the bundled userspace proxy (or stops at Psiphon if it was skipped).
   **Proxy mode removes the root and TUN requirement.** It still runs a
   third-party data plane: sing-box and sing-openvpn are pinned and patched for
   strict TLS, but you should review `helpers/riseup-proxy/NOTICE` and the pins.
   Riseup is also IPv4-only, and only traffic through the Riseup relay or
   helper is scoped to its tunnel — it is not a full-host VPN replacement. Its
   anonymous certificate API and gateway document are third-party services;
   they can change, rate-limit, or disappear without notice.
9. **The Riseup live check covered one gateway and one exit address.** Gateway
   cycling, failure recovery, and the Psiphon→Riseup/WARP handovers are covered
   offline by `t107` and `t108`, not by a multi-hour live soak. The live check
   used `OUC_VERIFY=0`, so it proves tunnel and relay egress, not a model
   request.

## Evidence

Every claim above traces to a command that ran on a real machine; the
transcripts and measurements are recorded in `TEST_RESULTS.md` and the evidence
files. The live harness lives in `tests/lab3/` (driver, provisioning, and the
dead-man's switch that puts the machine back if a tunnel test severs it); the
JSON it writes is uploaded as a workflow artifact and copied into
`tests/lab3/evidence/` for inspection.

### Qualification at a glance

| Suite | Result |
| --- | --- |
| Offline suite (`tests/run_tests.sh --offline`) | **96 passed / 0 failed / 6 skipped** |
| Riseup backend (`tests/t107_riseup_backend.py`) | **28/28 passing** as root on a disposable runner; without root, the 20 unprivileged cases pass and the 8 root-only cases skip |
| Riseup userspace helper (`tests/t108_riseup_proxy_helper.py`) | **22/22 passing**: profile mapping, strict-TLS patch, build policy, checksum-pinned prebuilt, Go unit tests, and the supervised-tunnel health gate |
| Chaos (`tests/chaos.sh`) | **8/8 scenarios recovered** |
| `opencode-free-pi` Node suite | **90/90 passing** |
| `opencode-free-pi` bridge tests | **9/9 passing**, including free-tier 429 rotation/retry |
| `opencode-free-pi` unprivileged installer | applied both Psiphon patches to `ouc.py` 2.7.2, carried the Riseup helper source, and built it with Go |

The 6 skipped offline tests are destructive real-WARP tests. The 429 test uses
the existing fake `ouc` integration, so it proves the bridge's rotation/retry
contract without consuming real free-tier quota. The 2.7.2 run repeated all of
these on a fresh disposable Codespace, then deleted it. The integration check
used `setup-ouc-user.sh` from `opencode-free-pi` 2.11.5 against this tree as an
unprivileged user: it applied the Psiphon-pinned fallback and server-list
patches to OUC 2.7.2, built the Riseup helper, started Psiphon in proxy mode,
and completed a no-root `ouc hop --backend riseup` to a Riseup exit. The
disposable live check also confirmed the pushed DNS resolver and a rejected
wrong CA.

### Riseup qualification

In a disposable GitHub Codespace, with OpenVPN installed only there and
`OUC_VERIFY=0`:

```text
host direct: 4.155.45.98
ouc hop --backend riseup --wait 180
→ backend: riseup, gateway vpn02-par.riseup.net (Paris)
→ new block: 51.159.198.48/32
→ ✓ rotated in 4.15s

bridge egress: 51.159.198.48
relay egress:  51.159.198.48
```

This proves a real OpenVPN tunnel and userspace SOCKS5 relay. It does not prove
a model request or every Riseup gateway. The disposable Codespace was deleted
after the run; no credentials were written to the repository or logs.

The bundled userspace engine was built from the pinned sing-box and
sing-openvpn sources with the strict-TLS patch, then qualified on a separate
disposable Codespace. With no root and no `/dev/net/tun`, the same SOCKS5
request returned `51.159.198.48` through the userspace tunnel while the direct
address was `2a09:bac1:76c0:830::2e9:a7`. A gateway presented with the wrong CA
was rejected with `x509: certificate signed by unknown authority`, and DNS was
resolved through the pushed `10.42.0.1`. `t107` covers the lifecycle with a fake
helper (including a portable user-level supervisor without sudo); `t108` covers
the profile mapping, the strict-TLS patch, the build script's refusal to ship
`InsecureSkipVerify: true`, and the checksum-pinned prebuilt path.

### Live harness evidence

```
tests/lab3/evidence/
├── state-pre.json / state-post.json   machine before and after (18-check audit)
├── gap1.json                          wall while Psiphon carries traffic
├── gap2.json                          tunnel-mode ⇄ fallback guard handover
├── chaos1..6.json                     one file per attack
├── audit.txt                          18/18 preservation report
├── supervisor.log                     what the daemon actually said
└── git-verify.json                    tested file == pushed commit
```

A phase that fails writes its failure into the same JSON with the reason, so an
absent file means "not run", not "passed".

### Preservation audit (18 checks, before vs after)

| # | Check | # | Check |
| --- | --- | --- | --- |
| 1 | real internet still works, same IP | 10 | no orphan tunnel process |
| 2 | `/etc/hosts` byte-identical | 11 | fallback SOCKS port closed |
| 3 | `/etc/resolv.conf` byte-identical | 12 | HTTP bridge stopped |
| 4 | IPv4 routes unchanged | 13 | tested controller == pushed commit |
| 5 | IPv6 routes unchanged | 14 | no local-only edits left |
| 6 | IPv4 policy rules unchanged | 15 | escalation on the 5th failed WARP |
| 7 | IPv6 policy rules unchanged | 16 | fallback exit ≠ host's own address |
| 8 | IPv4 firewall unchanged (counters normalised) | 17 | wall rotated with no human involved |
| 9 | IPv6 firewall unchanged | 18 | ≥3 regions carry the same conversation |

## Release notes

| Version | Headline |
| --- | --- |
| **2.7.3** | The bundled Riseup helper supervises sing-box instead of `exec`ing it: a real SOCKS5 `CONNECT` gates startup, periodic probes kill a tunnel that stops passing traffic, and a non-zero exit lets `ouc` fall back to WARP/Psiphon. A listening port without the readiness marker is no longer trusted |
| **2.7.2** | Riseup proxy mode ships a maintained userspace engine: a small Go launcher for sing-box pinned to `64417bc` with the OpenVPN endpoint, plus a strict-TLS sing-openvpn patch that removes `InsecureSkipVerify`, verifies the gateway's short certificate name, and rejects a profile without one. `install.sh` builds it when Go is available or installs a checksum-pinned prebuilt; unprivileged hosts default to proxy mode. Live leak and wrong-CA checks recorded in `TEST_RESULTS.md` |
| **2.7.1** | Optional Riseup proxy mode for hosts without root or TUN: `OUC_RISEUP_MODE=proxy` delegated to an operator-supplied userspace OpenVPN-to-SOCKS5 helper, skipped the `riseup-socks` relay, and used the owner-scoped guard. A helper was not yet bundled because the tested prototype failed open on TLS verification |
| **2.7.0** | Riseup becomes the third rung: anonymous certificate API, host-mode OpenVPN with `--route-nopull`, and a root-owned userspace SOCKS5 relay bound to the tunnel. The bridge epoch now includes `route_generation`, failed fallbacks restore the live prior route, uninstall removes only installer-owned Psiphon binaries, and the Riseup relay accepts hostname targets |
| **2.6.5** | The tunnel-mode fallback actually moves: WARP's TUN comes down (`mode proxy`, resolver kept) before Psiphon is probed, the pin is lifted before the probe, opencode is handed the bridge while Psiphon carries traffic, and the full tunnel guard is re-armed on return. The exit probe now measures the bridge instead of the host, `OUC_KILLSWITCH=1` re-arms a guard a proxy install disabled, and the rotation budget scales with the region list |
| **2.6.4** | `ouc stop` reaps orphaned tunnels even with a stale pidfile, ownership is the config path not the binary name, and a daemon-spawned continuation no longer refuses for lack of a model |
| **2.6.3** | A cold Psiphon bootstrap is retried once with a longer budget instead of being reported as a provider failure |
| **2.6.2** | A failed escalation hands the machine back honestly: the last walled tunnel is stopped instead of left running, and `active_backend` returns to what was actually carrying traffic |
| **2.6.1** | The daemon can now resume the session it rotated for: a spawned auto-resume waits for the rotation lock instead of refusing it, the resume window covers a full multi-region escalation (`OUC_AUTO_RESUME_WINDOW`, 900 s), and `resume.lock` is released when the child starts |
| **2.6.0** | Tunnel mode ⇄ Psiphon handover fixed (guard dialects, pin handover, fallback respawn); chaos suite `t83`–`t88` |
| **2.5.1** | Five defects that only appear against the real binaries: the `-formatNotices` notice shape, the daemon's write-only stdin (`EBADF`), the tunnel dying with its parent (`EPIPE`), a wall dropped during a repair, a phantom fallback timestamp |
| **2.5.0** | Psiphon as an automatic fallback backend: the escalation ladder, region round-robin, `DisableReplay`, unified `/64`+`/32` blacklist |
| **2.4.x** | Native v2 runner, transport resilience, crash-safe journal, agent budgets |
| **2.3.x** | Non-root ownership, proxy mode, the HTTP↔SOCKS5 bridge |
| **2.2.x** | Kill-switch that can never block its own repair |

Full detail: [CHANGELOG.md](CHANGELOG.md).
Earlier narrative report: [REAL-OPENCODE-TEST.md](docs/reports/REAL-OPENCODE-TEST.md).

---

<div align="center">

**Status: research tool.** It is honest about failing, refuses to claim a
rotation it has not verified, and prefers leaving your internet working to
holding a guard it cannot justify.

</div>
