# SECURITY.md — opencode-unlimited 2.7.2

> Triple-engine build: WARP (primary) + Psiphon (automatic fallback) + optional
> Riseup (third rung). Riseup **TUN mode** requires OpenVPN, root, and
> `/dev/net/tun`. Riseup **proxy mode** runs the bundled userspace helper and
> needs no TUN or root. The helper is sing-box pinned to a tested commit with a
> strict-TLS patch; it never disables certificate verification. Tunnel mode is
> qualified live; proxy mode is qualified offline by `t107`/`t108` and live on
> one gateway with a leak check and a wrong-CA rejection. See
> `TEST_RESULTS.md` and the live evidence in
> `tests/lab3/evidence/43736082698/` (18/18 core + 6/6 chaos checks on a fresh
> root runner). Read [BEGINNER_GUIDE.md](BEGINNER_GUIDE.md) for the
> plain-English walkthrough. The agent guardrails are not a security sandbox;
> proxy environment variables do not guarantee that every arbitrary tool uses
> the proxy.

This file states exactly what this tool does to your machine, what it can
expose, and how it fails. It is written so you can decide whether the
trade-off is acceptable — not to reassure you.

---

## 1. The one thing you must know

**While a rotation is in progress, your real IP address is visible to the
network.**

That is not a bug and it cannot be avoided. To get a new IPv6 block the tool
must delete the WARP registration and create a new one, and that requires
talking to Cloudflare *outside* the tunnel. Blocking that traffic is exactly
the deadlock that made the original version cut people off from the
internet.

So the design decision is explicit:

> Your internet access always wins over your privacy.

Concretely:

| Moment | Firewall | Real IP visible? |
|---|---|---|
| Normal operation, tunnel up | `OUC_LEAKGUARD` armed | No |
| Rotation / repair in progress (~17–20 s) | rules removed first | **Yes** |
| Rotation succeeded | rules re-installed | No |
| Rotation failed, tunnel still up | rules re-installed | No |
| Rotation failed, tunnel down | rules stay removed | **Yes**, and `state.json` says `degraded: true` |

Every window where the guard is off is written to the log as a `SECURITY`
line, and `ouc status` shows a loud `DEGRADED` warning until the tunnel is
back. There is no silent leak.

If you would rather never take that window, turn the kill-switch off
entirely (`OUC_DISABLE_KILL_SWITCH=1`): the tool then never touches
`iptables`, and WARP alone decides what your IP is.

## 2. What the leak guard actually is

The guard is a single chain, `OUC_LEAKGUARD`, jumped to from `OUTPUT`, in
both `iptables` and `ip6tables`. It has **two dialects**, and the active one
is recorded in `state.json` as `guard_mode`:

### 2.1 `guard_mode=tunnel` (WARP is the active engine)

Traffic may leave only through WARP's TUN device (`CloudflareWARP`). IPv4:

```
iptables -N OUC_LEAKGUARD
iptables -A OUC_LEAKGUARD -o lo -j ACCEPT                                  # loopback
iptables -A OUC_LEAKGUARD -m state --state ESTABLISHED,RELATED -j ACCEPT   # replies
iptables -A OUC_LEAKGUARD -d 10.0.0.0/8 -j ACCEPT                          # your LAN
iptables -A OUC_LEAKGUARD -d 172.16.0.0/12 -j ACCEPT
iptables -A OUC_LEAKGUARD -d 192.168.0.0/16 -j ACCEPT
iptables -A OUC_LEAKGUARD -d 162.159.0.0/16 -j ACCEPT                      # WARP control API
iptables -A OUC_LEAKGUARD -d 188.114.0.0/16 -j ACCEPT                      # WARP endpoints
iptables -A OUC_LEAKGUARD -o CloudflareWARP -j ACCEPT                      # the tunnel
iptables -A OUC_LEAKGUARD -j DROP                                          # everything else
iptables -I OUTPUT -j OUC_LEAKGUARD
```

IPv6 is the same idea with `fe80::/10` (link-local) and `2606:4700::/32`
(Cloudflare) allowed, everything else dropped.

### 2.2 `guard_mode=proxy` (Psiphon or a userspace Riseup engine is active)

When the tool escalates to Psiphon, WARP's TUN device is brought down
(`warp-cli mode proxy` — the TUN goes away but warp-svc's resolver stays),
so the tunnel dialect would block Psiphon's own relays. The guard therefore
switches dialect **before** the TUN drops:

- egress is scoped to the **local bridge** (`127.0.0.1`, the HTTP↔SOCKS5
  bridge on port 8080) and to the proxy engine's relay traffic, instead of to
  `CloudflareWARP`;
- the `/etc/hosts` IPv6 pin for `opencode.ai` is **lifted**, because both
  Psiphon and Riseup exits are IPv4 and the pin would force IPv6 that cannot
  reach them;
- `state.json` records `guard_mode: "proxy"` and `pin_lifted_for_backend`,
  so `ouc status` shows exactly which dialect is armed and why.

Riseup proxy mode uses the same owner-scoped dialect because its userspace
helper dials out over the host interface. The owner rule drops traffic from
`OUC_TARGET_UID`, so the helper must run under a **different UID** from the
managed `opencode` account; the installed supervisor runs it as root. A
portable unprivileged deployment (`ouc start --portable`) disables the kill
switch explicitly because installing firewall rules needs root, so the helper
and `opencode` may share a UID and the guard is absent. When WARP itself is in
proxy mode, `ouc` disables the guard entirely (`Firewall.installed()` is
false), as it did before this change.

When WARP recovers, the handoff reverses: the tunnel dialect is re-armed and
the IPv6 pin is re-installed. The transition is atomic from the guard's point
of view — there is no moment where both dialects are absent.

### 2.3 Honest consequences of the allow-list

- Traffic to Cloudflare's WARP endpoints is allowed **outside** the tunnel
  (in tunnel dialect). It must be — otherwise the tunnel could never be
  re-established. If you point other software at those exact ranges, it would
  bypass the guard.
- Link-local and RFC1918 traffic is allowed, so LAN discovery keeps working.
- In proxy dialect, only loopback (the bridge) and Psiphon's relays are
  allowed out. Direct egress to the internet is dropped, so a dead Psiphon
  cannot silently fall back to your real IP.

Nothing is inspected, redirected, modified, NATed or logged, and no other
chain or table is touched. `ouc killswitch status`,
`sudo iptables -S OUTPUT | grep OUC` and `ouc status` show exactly what is
installed and which dialect is armed.

The chain is removed by: `ouc stop`, `ouc rescue`, `ouc uninstall`, the
systemd `ExecStopPost` hook (so a crashed service cannot leave you
firewalled), the supervisor's `SIGTERM`/`SIGINT` handler, and
`uninstall.sh`'s final sweep. `t10`, `t11`, `t15`, `t21`, `t32` and `t34`
all assert this from different angles. `ouc rescue` always restores the
exact baseline firewall and `/etc/hosts` state (verified byte-for-byte in
the live evidence: `hosts_matches_baseline`, `iptables_matches`,
`ip6tables_matches`).

## 3. Privileges

| Component | Runs as | Needs root for |
|---|---|---|
| `install.sh` | root (required) | writing the unit, the program, the state dir |
| supervisor | root (systemd service or daemon) | `warp-cli`, `iptables`, reading opencode's log |
| `ouc hop` as a user | you | nothing — it drops a request file |
| `ouc status`, `ouc doctor` | anybody | nothing (read-only state) |
| Riseup TUN engine (`openvpn` + `riseup-socks`) | root (under the supervisor) | TUN device, `SO_BINDTODEVICE`, relay bind |
| Riseup userspace helper (proxy mode) | the account that starts it: your user under `ouc start --portable`, root under the installed supervisor | nothing by design — no TUN, no privileged port, no firewall rule |

**No sudoers file is installed.** The original version shipped
`/etc/sudoers.d/opencode-unlimited` granting passwordless root for a script
the logged-in user could overwrite — that is local privilege escalation with
extra steps. This version has no such entry and deletes the old one on
install and on uninstall.

`/usr/local/bin/ouc` is a two-line `exec` wrapper (root-owned, `0755`);
the program itself lives in `/usr/local/lib/opencode-unlimited/ouc.py`
(root-owned, `0755`, not writable by your user).

Riseup proxy mode does **not** add a privileged helper. `ouc` starts the
bundled launcher as the same account as the supervisor (or as your user under
`ouc start --portable`), with the proxy environment scrubbed and a generated
profile under the state directory. The launcher writes the generated sing-box
JSON with mode `0600`, `exec`s the pinned sing-box binary, and owns the SOCKS5
listener as an ordinary process. It installs no setuid bit, no sudoers entry,
and no firewall rule.

The bundled engine is built from pinned sources: sing-box commit
`64417bc8e802367a2fb25edaddf6dee06bbed29c` and sing-openvpn
`v0.1.1-0.20261125120933-28a40b4ceb1f`. The local patch removes
`InsecureSkipVerify: true`, sets `ServerName` from the profile's
`# ouc-tls-server-name`, and rejects a profile without a name. Go therefore
verifies the chain, the certificate name, and the validity window; there is no
fail-open path. The build script checks the patched source before compiling.
The helper rejects `tls-crypt`, `tls-auth`, compression, and multiple `remote`
directives rather than approximating them.

`OUC_RISEUP_PROXY_BIN` can still replace the bundled launcher with an
operator-supplied helper. That override is **not** audited by this project:
its privilege and TLS behavior are yours to verify. The bundled helper is
GPL-3.0-or-later code from sing-box/sing-openvpn; see
`helpers/riseup-proxy/NOTICE` for the pins and the source offer.

## 4. The unprivileged hop channel

`ouc hop` as a normal user writes a small JSON request
(`{"id": …, "ts": …, "user": …}`) and waits for a result file. Two
locations, tried in order:

1. `~/.local/state/opencode-unlimited/hop.request` — owned by your user
2. `/tmp/opencode-unlimited/hop.request` — mode `1777`, only if (1) is not
   writable

The root supervisor polls both. Consequences you should know:

- On a **single-user** machine this is harmless.
- On a **shared** machine, any local user can ask the supervisor to rotate
  the tunnel — i.e. use up WARP registrations and briefly change the
  machine's egress. They cannot read your files, run arbitrary commands, or
  change configuration: the request contains no command, only an id.
- If you do not want that, delete `/tmp/opencode-unlimited` usage by making
  `~/.local/state` writable for the target user (the normal case), or do not
  install the tool on multi-user hosts.

## 5. What this tool never does

Explicitly, verified by tests:

- never writes, appends to, or filters opencode's output (`t02`);
- never creates or edits `AGENTS.md`, `CLAUDE.md`, prompt files, shell
  profiles, `bashrc`, cron of the user, or any config belonging to another
  program (`t01`, `t21`);
- never includes advertising, referral links, signatures, or instructions
  aimed at a language model (`t01`);
- never removes `~/.local/bin/opencode` unless it installed it there
  (`--wrap`), and restores the previous entry point otherwise (`t21`);
- never installs a sudoers rule, a self-restoring watchdog, or a second copy
  of itself;
- never deletes your WARP registration on uninstall (you may use WARP for
  other things);
- never deletes a `psiphon-tunnel-core` binary it did not install (an
  operator-supplied binary is left in place on uninstall);
- removes the bundled Riseup helper with its library directory, but never
  deletes an operator-supplied `OUC_RISEUP_PROXY_BIN` outside that tree;
- never sends telemetry. Outbound connections are `warp-cli` to Cloudflare,
  `psiphon-tunnel-core` to Psiphon's relays, the Riseup service document and
  gateway (host-mode OpenVPN or the bundled sing-box helper), and the egress
  probe (`https://api64.ipify.org` by default, changeable with `OUC_PROBE_URL`
  or replaceable by your own command with `OUC_PROBE_CMD`).

## 6. Data written

| File | Content | Mode |
|---|---|---|
| `state.json` | offsets, hashes, hop counter, blacklisted blocks (`/64` + `/32`), last error, active backend, guard dialect | `0644` |
| `supervisor.log`, `ouc.log` | operational log, rotated, no payloads or prompts | `0644` |
| `supervisor.pid`, `heartbeat` | pid + timestamp | `0644` |
| `hop.request` / `hop.result` | request id, old/new block, timing | `0644` |
| `psiphon/psiphon.config` | Psiphon bootstrap config (public values only, no credentials) | `0644` |
| `psiphon/psiphon.pid`, `psiphon/psiphon.log` | fallback tunnel pid + log | `0644` |
| `psiphon/data/` | Psiphon's datastore (server list cache) | `0755` |

Lock files (`state.lock`, `rotation.lock`, `supervisor.lock`) are mode `0666`
so both the root supervisor and the unprivileged user can flock them. The
Psiphon config contains only public bootstrap values (propagation channel,
sponsor id, server-list URLs and keys) — no account, no token, no secret.

No prompts, no completions, no file contents, no tokens, no account
credentials are ever logged. The only thing read from opencode is the tail
of its own log, and only to look for the two quota strings.

## 7. Threat model, briefly

| Threat | Covered? |
|---|---|
| WARP drops, traffic leaks out of the real interface | Yes, by the leak guard (except during repairs — see §1) |
| WARP is walled and the machine loses internet | Yes — the supervisor escalates to Psiphon, then to Riseup when OpenVPN is available |
| Psiphon's regions are exhausted or it cannot carry traffic | Yes — the ladder tries Riseup; without OpenVPN it reports the failure honestly |
| Psiphon or Riseup dies and traffic falls back to the real IP | No — the guard scopes egress to the active backend; direct egress is dropped |
| Rotation fails and the machine loses internet | Yes — that is the bug this rewrite exists to fix |
| A stale firewall rule survives a crash | Yes — `ExecStopPost`, `SIGTERM` handler, uninstall sweep |
| A local user escalates to root through this tool | Yes — no sudoers, no user-writable root script |
| Cloudflare links your rotations to one device | No. New registrations can still be correlated by IP, timing or account. This is not an anonymity tool, and rotating does not hide you from Cloudflare. |
| Psiphon links your exits to one operator | No. Psiphon is a censorship-circumvention tool, not an anonymity guarantee; your exits can be correlated by Psiphon and the relay operators. |
| Your ISP or a local observer sees the repair window | No — see §1. |
| Someone reads your `~/.local/share/opencode` logs | Out of scope; those are opencode's own files. |

## 8. Reporting / auditing

Everything is Python standard library in one file, plus three shell
scripts. Read it in an afternoon:

```bash
wc -l ouc.py install.sh uninstall.sh opencode-warp
grep -n "subprocess" ouc.py     # every external command it runs
grep -n "iptables" ouc.py       # every firewall change
grep -rn "AGENTS\|Telegram\|signature" ouc.py install.sh   # should be empty
```

To verify the claims yourself instead of trusting this document:

```bash
bash tests/run_tests.sh --offline
```

`t01` scans the shipped tree for advertising, `t02` asserts byte-identical
wrapper output, `t10`/`t32` assert you keep your internet when things break,
`t12` asserts the kill-switch can be disabled, `t21` asserts nothing is left
behind.
