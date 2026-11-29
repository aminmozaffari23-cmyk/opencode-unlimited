# CHANGELOG — opencode-unlimited

## 2.7.3 — Fail the Riseup tunnel when sing-box stops passing traffic

### Fixed

* The bundled Riseup helper now supervises sing-box instead of `exec`ing it.
  `sing-box run` keeps retrying an unreachable OpenVPN gateway while its SOCKS
  inbound stays open, so the old helper looked healthy forever and `ouc` never
  fell back to WARP/Psiphon. The supervisor:
  * probes the listener with a real SOCKS5 `CONNECT` before declaring the
    tunnel ready (`--startup-timeout`, default 30s);
  * writes `<profile>.singbox.json.ready` only after that probe succeeds;
  * re-probes every `--health-interval` (default 10s) and kills sing-box,
    removes the marker, and exits non-zero after `--health-failures`
    consecutive failures (default 3);
  * exits non-zero if sing-box dies before or after the tunnel is healthy;
  * writes `<profile>.singbox.json.failed` with the reason when it gives up,
    because a detached helper's exit status is otherwise invisible to `ouc`.
* `ouc` waits for the readiness marker before treating a listening port as a
  usable Riseup backend, and `connected()`/`ensure_relay()` reject a port that
  has not passed the probe. The pidfile names the supervisor; port ownership
  accepts the supervised sing-box child via its parent PID.
* `ouc` consumes a fresh failure marker and escalates to Psiphon (or the
  configured ladder when Psiphon is unavailable) instead of restarting the
  same gateway that just failed its own health gate. Measured live: the helper
  detected a SIGSTOPped sing-box after 39s, exited 2, and `ouc` moved to
  Psiphon in 10.8s with no retry loop.
* `stop_tunnel()` removes the readiness and failure markers so a stopped or
  killed helper cannot leave a stale signal behind.
* `t108` covers the healthy lifecycle, startup refusal, early sing-box exit, a
  post-start health failure that must kill sing-box and exit non-zero, and the
  failure marker. `t107` covers the supervisor/child pidfile, port-ownership,
  failure-marker consumption, stale-marker handling, and the fallback decision.

## 2.7.2 — Bundled strict-TLS Riseup userspace proxy

### Added

* `helpers/riseup-proxy/`: a small Go launcher that turns the profile written
  by `ouc` into a narrow sing-box configuration and `exec`s the pinned binary.
  sing-box supplies the `openvpn-client` endpoint, the userspace network stack,
  and the SOCKS5 inbound; the launcher only validates and maps the profile. No
  root, no `/dev/net/tun`, no route or firewall changes.
* `build.sh`/`Makefile` build the launcher and sing-box from pinned sources
  (sing-box `64417bc8e802367a2fb25edaddf6dee06bbed29c`, sing-openvpn
  `v0.1.1-0.20261125120933-28a40b4ceb1f`, `-tags with_openvpn`,
  `CGO_ENABLED=0`), or install a tarball only when both a URL and a SHA-256 are
  supplied.
* `install.sh` builds the helper when a Go toolchain is present, installs a
  prebuilt pair from `helpers/riseup-proxy/bin` when present, and otherwise
  skips it without breaking the rest of the ladder. `--with-riseup-proxy`
  requires it; `--without-riseup-proxy` skips it. On a host without a TUN
  device the installer persists `OUC_RISEUP_MODE=proxy`; unprivileged
  controllers also default to proxy.
* `OUC_RISEUP_TLS_SERVER_NAME` overrides the gateway certificate name. The
  generated profile carries `# ouc-tls-server-name` (derived from the gateway
  host, e.g. `vpn02-par`), so the helper can verify the certificate instead of
  disabling hostname checking.
* `t108` covers the profile-to-sing-box mapping, the strict-TLS patch, the
  build script's refusal to ship `InsecureSkipVerify: true`, the Go unit tests,
  and the checksum-pinned prebuilt path. `t107` now also proves that the
  post-exec sing-box PID owns the SOCKS port and that orphan cleanup recognises
  the generated configuration.

### Security

* `patches/sing-openvpn-strict-tls.patch` sets `ServerName` from the profile
  and changes `InsecureSkipVerify: true` to `false`; a profile without a TLS
  name is rejected. Go verifies the chain, the certificate name, and the
  validity window before sing-openvpn's additional OpenVPN checks run. There is
  no fail-open path.
* Live qualification on a fresh disposable Codespace with no root and no TUN:
  the tunnel established to the Riseup gateway, SOCKS5 returned the Riseup
  exit `51.159.198.48` while the host's direct egress was `51.143.4.82`, DNS
  resolved through the pushed `10.42.0.1`, and a wrong CA was rejected with
  `x509: certificate signed by unknown authority` without carrying traffic.
* sing-box and sing-openvpn are GPL-3.0-or-later; `NOTICE` records the pins,
  the source offer, and sing-box's name/association clause. The launcher is
  named `ouc-riseup-proxy` and does not present itself as sing-box.
* The helper still rejects `tls-crypt`, `tls-auth`, compression, and multiple
  `remote` directives rather than approximating them.

### Fixed

* Riseup `pid()`, orphan cleanup, and port ownership accept the `exec`ed
  sing-box command line (`sing-box run -c <profile>.singbox.json`) while still
  requiring the private generated path. A stray `sing-box` cannot inherit the
  pidfile.
* `status`, `doctor`, `backend_report`, and `config_text` report the TLS name
  and the built-in engine; the `proxy` mode error now names the build script.

### Tests

* Offline suite: see `TEST_RESULTS.md` for the exact count from the disposable
  Codespace. `t107`: 28 tests (20 unprivileged, 8 root-only). `t108`: 19 tests.
* The `opencode-free-pi` proxy-mode integration is re-run against this tree;
  see `README.md` and `TEST_RESULTS.md`.

## 2.7.1 — Riseup proxy mode for hosts without root or TUN

### Added

* `OUC_RISEUP_MODE` (`tun` default, `proxy`) and `OUC_RISEUP_PROXY_BIN`.
  Proxy mode starts an operator-supplied userspace OpenVPN-to-SOCKS5 helper in
  the foreground with `--config`, `--listen`, and `--dns`, then waits for its
  listener. It needs no root, creates no TUN device, skips the `riseup-socks`
  relay, and refuses to trust a SOCKS port owned by a different PID.
* The generated profile in proxy mode uses `dev tun` without the host-mode
  `persist-key`, `persist-tun`, or `route-nopull` directives. The helper is
  expected to verify the gateway certificate, resolve names through the
  tunnel, and exit non-zero when the tunnel drops.
* `status`, `doctor`, `backend_report`, `stop`, and the guard handover are
  mode-aware. A userspace Riseup engine uses the owner-scoped `proxy` guard
  dialect instead of the TUN-shaped Riseup dialect. An unknown mode fails
  closed with a clear error instead of silently falling back to TUN.

### Security

* No userspace helper is bundled. Riseup advertises only OpenVPN and obfs4,
  and its profile sets `dev tun`; stock OpenVPN cannot expose an inbound
  SOCKS5 or HTTP proxy. A tested prototype (`galang-rs/ovpn` plus a userspace
  TCP/IP stack) reached a real Riseup exit without root or TUN, but it sets
  `InsecureSkipVerify: true` and its CA callback continues after a
  verification failure. Shipping it would silently accept an invalid gateway
  certificate, so the default remains `tun` and the helper contract is
  documented in `README.md` and `SECURITY.md`.

### Tests

* `t107` adds seven cases: proxy mode requires a helper and does not accept a
  missing `openvpn`; a helper is accepted without OpenVPN; an unknown mode
  fails closed; the userspace profile omits host-mode directives; the engine
  starts and stops without root or TUN; a full `ouc hop --backend riseup`
  runs with the fake helper while starting neither OpenVPN nor the relay; and
  a portable user-level supervisor completes the same hop with no sudo. When
  the suite itself runs as root, that last case demotes its child to the
  ordinary checkout UID so it still tests the unprivileged path.
* Offline suite: 95 passed / 0 failed / 6 skipped. `t107`: 23 tests (15 run
  unprivileged, 8 root-only). A fresh disposable Codespace re-runs the root
  cases and the Node bridge checks; see `README.md` for the exact evidence.

## 2.7.0 — Riseup third backend and rotation/bridge hardening

### Added

* Riseup is a third rung after WARP and Psiphon: an anonymous certificate API,
  host-mode OpenVPN with `--route-nopull`, and a root-owned userspace SOCKS5
  relay that binds every outbound socket to the Riseup tun device/IP. No
  account, network namespace, or policy routing is required. `ouc hop
  --backend riseup`, the escalation ladder, `status`, `doctor`, `stop`, and the
  installer report the backend; OpenVPN is detected, not installed.
* `active_socks_host` in `state.json` lets the bridge reach a non-loopback
  SOCKS endpoint, and `route_generation` gives each verified route change an
  epoch. The bridge drains on `(route_generation, backend, host, port)`, so a
  mere `hops`/`current` refresh no longer cuts healthy same-port tunnels.

### Fixed

* A failed fallback restores the live prior backend, or WARP, instead of
  leaving state pointed at a dead route; WARP's TUN is restored before a WARP
  return and only torn down after a fallback has actually taken over.
* Psiphon's `EstablishTunnelTimeoutSeconds` follows the caller's wait, and
  tunnel cores no longer inherit OUC's own HTTP proxy (bootstrap recursion).
* `cmd_uninstall` removes only Psiphon binaries the installer owns; an
  operator-supplied `OUC_PSIPHON_BIN` is left alone.
* The Riseup SOCKS5 relay decodes ATYP=3 hostnames as UTF-8. The previous
  `decode("idna", "replace")` raised `Unsupported error handling: replace`, so
  every hostname target failed while numeric targets passed.
* `sandbox_scope.py` treats Psiphon as optional for `chaos.sh`, which never
  escalates, while still requiring the shipped fake whenever a binary is set.
* `t105` bumps `route_generation` with each state change, matching the new
  bridge epoch contract.

### Tests

* `t107` covers provider-document parsing, OpenVPN config/certificate
  validation, the real relay (including a domain-name target), gateway
  cycling, `status`/`doctor`/`stop`, failed-rotation recovery,
  Psiphon-to-Riseup handover, contended hops, and proxy-environment scrubbing.
* Offline suite: 95 passed / 0 failed / 6 skipped. `chaos.sh`: 8/8 scenarios.
  `opencode-free-pi` Node bridge tests: 9/9, including free-tier 429 rotation
  and retry in a fresh session. Live disposable Codespace: Riseup hop from
  `4.155.45.98` to `51.159.198.48` in 4.15s via `vpn02-par.riseup.net`,
  measured through both the bridge and the relay.

### Bridge telemetry and offline fault coverage

* Bound bridge JSONL telemetry by size with configurable backups; create logs
  and rotated files privately and optionally hash target hostnames. Telemetry
  errors are best-effort and do not terminate a bridge connection.
* Scope offline test cleanup to a unique run identifier and sandbox, replacing
  broad process-name kills. Add offline bridge-log and datastore-fault tests.
* Fresh disposable run `43824245505` captured matching initial WARP epoch,
  an in-flight backup and before/after Psiphon PIDs on a successful duplicate
  cache bust, plus a four-turn TUI and 18/18 core audit. The audit's two
  sampled bridge processes limit the single-process claim; see `TEST_RESULTS.md`.
* Live disposable run `43819127051` exercised TTL return, a deliberately
  stopped-WARP bounce, a controlled measured-address duplicate cache bust, and
  four interactive TUI turns. Its artifacts and qualifications, including a
  stale first-epoch address field, are documented in `TEST_RESULTS.md`.

## 2.6.5 — a fallback that actually moves, and a guard that actually arms

Two defects that only a root machine with a real TUN device could show, both
found by the tunnel-mode window of the Phase-4 live matrix.

### Fixed

* **In tunnel mode the fallback was cosmetic.** With WARP's TUN device up, the
  Psiphon tunnel core's own dial-outs still went through WARP's interface, so
  every region reported the *same* egress as the host — `2a09:bac5:9f22:1678`
  for DE, NL and CA in one run. The controller correctly refused to call that a
  rotation ("egress equals the host's own address"), so escalation could never
  succeed while WARP held the default route, and the leak guard that exists to
  protect the WARP tunnel stayed pointed at a path nothing was using.
  `_activate_backend()` now takes WARP down when it activates Psiphon and brings
  it back (waiting for `Connected`) when it returns to WARP, recording
  `warp_tun_down_for_fallback` in `state.json` so `ouc status` and `rescue` can
  see which shape the host was left in.
* **A proxy install permanently disarmed the guard.** `install.sh --proxy`
  records `kill_switch: false`, because a TUN-shaped guard cannot arm without a
  TUN device — correct at install time, wrong forever after. On a host later run
  in tunnel mode, `ouc killswitch on` returned 1 with "could not install (see
  ouc doctor)" and `ouc doctor` said "off: disabled at install time", so the
  whole Gap #2 window measured a guard that was never there. `OUC_KILLSWITCH=1`
  now opts a host back in at runtime; `OUC_DISABLE_KILL_SWITCH=1` keeps its
  absolute veto, and `doctor` names which of the two applied.

* **A one-shot `ouc hop` escalation dialled into a guard that blocked it.**
  The tunnel-dialect rules scope egress to WARP's interface, so lifting the pin
  and dropping WARP was still not enough to let the Psiphon core out: the probe
  measured an empty egress (`psiphon@DE=-`) and the core logged "shutdown by
  controller" a second later. The long-running supervisor has always switched
  the guard to its owner-scoped proxy dialect in `enforce_firewall()`; the
  command-line path never did. `_clear_warp_tun_for_psiphon()` now performs the
  §2 handoff itself — proxy-compatible rules before the probe, full
  tunnel-dialect guard re-armed on the way back — and records the dialect in
  `state.json` where `status` and `ouc doctor` can report it.
* **The fallback check measured the host, not the fallback.** In tunnel mode
  `probe_egress()` probed **directly**, never through the bridge, so every
  Psiphon candidate returned whatever address the host was already using —
  WARP's IPv6 in one run, the bare IPv4 in the next once WARP was down — and the
  controller refused its own measurement as a leak ("egress equals the host's
  own address"). Fixed twice over: `probe_egress()` takes an explicit
  `proxy_url` and a `strict` flag that refuses to fall back to the direct path
  (a leak check that can answer from the leaking path is not a leak check), and
  the Psiphon candidate probe now goes through the bridge opencode will use.
* **The pin outlived the probe it invalidates.** §2 says the IPv6 pin goes when
  the fallback starts; it was being lifted only after a Psiphon exit succeeded.
  With WARP's TUN down the pin still sent `api.opencode.ai` to a WARP address
  that no longer existed, so the rotation's own verification failed ECONNREFUSED
  and the run reported a Psiphon failure that was ours. The pin is now lifted
  before the first probe and re-installed with the tunnel on the way back.
* **The guard was re-armed before the tunnel it protects existed.** On the return
  leg the tunnel-dialect rules were installed while WARP was still a
  proxy-mode daemon with no interface, so `install()` correctly degraded itself
  to `off` — and nothing re-armed it afterwards. A live return ended
  unprotected (`guard_mode: off`) with the pin back in place. The return leg now
  reconnects the tunnel first, then the guard, then the pin.
* **Taking WARP down took the resolver with it.** `disconnect` removed the TUN
  device *and* the DNS service, so once the tunnel was out of the way every name
  lookup inside the fallback failed (`getaddrinfo EAI_AGAIN opencode.ai` on a
  real runner) — a working tunnel that nothing could reach through. The
  fallback now puts WARP into `mode proxy`, which removes the default route and
  keeps `warp-svc`'s resolver, and restores `mode warp` on the way back.
* **In tunnel mode opencode was launched with no proxy at all.** Correct while
  WARP owns the traffic, fatal while Psiphon does: the guard's owner-scoped
  rules drop opencode's direct egress, so a rotation that had already found a
  good exit then failed its own verification with `ECONNREFUSED` from opencode.
  `opencode_env()` now follows the active backend and hands opencode the bridge
  whenever Psiphon is carrying traffic, and only then.
* **`ouc hop --backend warp` could not rotate out of a Psiphon episode.**
  The WARP phase probed before restoring WARP's TUN, so it measured the bare
  host route and failed with "no fresh /64 available right now … [nothing]" —
  there was no tunnel to measure. The return leg now restores WARP first.
* **`ouc killswitch on` installed the rules but left `state.json` saying
  `guard_mode: null`.** The CLI built its `Firewall` without a state handle, so
  `_record_mode()` no-opped: a live run showed 19 real rules in `iptables` while
  `status` claimed no guard at all. It now passes the state through.

* **The rotation budget covered one attempt, not one rotation.** The default
  45 s `OUC_ROTATION_TIMEOUT` was compared against the *whole* search, and a
  single walled exit costs about 40 s to prove honestly — so a run that met one
  bad exit reported "no working Psiphon exit right now" after asking one of the
  eleven regions it knows. The budget now scales with the region list, keeps a
  hard bound (no tight loop), and says out loud when it stops early.

* **`bridge --listen …:0` served a listener nobody could find.** Port 0 asks the
  kernel to pick, and the result cannot be reached, stopped by port, or
  attributed later — it is exactly the shape of an orphan. The CLI now refuses
  it with a message naming the setting; `Bridge.start()` refuses to spawn one.

* **The bridge was injected on the wrong condition, leaving a dead window
  mid-handover.** `opencode_env()` handed opencode the bridge only when
  `active_backend` was already `psiphon`, but the guard switches to its
  owner-scoped dialect *before* the backend field does — and in that window
  direct egress is dropped while opencode is told to go direct. Measured live as
  `Failed to fetch models.dev` from a run that was resuming across exactly such
  a handover. The bridge is now injected when Psiphon is active **or** when the
  guard is in proxy dialect, which is precisely when the bridge is the only way
  out.
* **`ouc stop` left foreground rotations running.** Stop stopped the
  supervisor, the bridge and the tunnel — and nothing else. A `hop` that
  outlived its caller (the ordinary result of a wrapper timing out and killing
  `sudo` but not the python child) kept the rotation lock for **forty minutes**
  on a real runner, made the next phase fail with "rotation already in
  progress", and re-created a bridge after teardown. Stop now reaps in-flight
  controllers for this state dir (`hop`, `watchdog`, `supervise`, `run`,
  `resume`), waits, escalates, logs what it stopped, and re-stops the bridge
  afterwards in case a dying rotation re-ensured one.

### Tests

* **t95** (22 checks) — the guard arms over an install-time default and records
  its dialect, a real rule reaches the firewall, escalation in tunnel mode takes
  WARP down, the state and the log record it, the return brings WARP back up and
  clears the flag, the guard is proxy-compatible while Psiphon carries traffic
  and fully re-armed when WARP takes over again, and a fallback with no usable
  exit fails loudly *and* leaves WARP's TUN up instead of a host with no tunnel.

### Packaging: the installer wires up both engines

A real user running `install.sh` now gets the same dual-engine experience the
live matrix proved, instead of having to install `psiphon-tunnel-core` by hand.

* **`install.sh --with-psiphon`** (the default) downloads
  `psiphon-tunnel-core` from Psiphon-Labs, verifies it is a real x86_64 ELF
  binary, and places it at `/usr/local/bin/psiphon-tunnel-core` (`0755`).
  `--without-psiphon` opts out; `OUC_PSIPHON_BIN_SRC` copies an
  operator-supplied binary instead of downloading (air-gapped installs).
  Upstream publishes x86_64 only, so on `aarch64` the fallback is reported
  unavailable rather than installing a wrong-arch binary.
* The installer creates `/var/lib/opencode-unlimited/psiphon/` and its `data/`
  subdirectory with the v2.3.1 ownership rules (`SUDO_USER`, lock files `0666`),
  so a non-root `ouc hop --backend psiphon` never hits `PermissionError`.
* **`ouc doctor`** now checks the Psiphon engine in both tunnel and proxy mode:
  binary installed and executable, bootstrap config present and well-formed,
  with the exact fix command when it is missing.
* **Uninstall** stops any running `psiphon-tunnel-core`, removes the binary
  only if the installer placed it (an operator-supplied binary is left alone),
  and cleans `/var/lib/opencode-unlimited/psiphon/`. `install.sh --uninstall`
  delegates to `uninstall.sh`.
* **Repo hygiene:** phase reports moved to `docs/reports/`, the live harness
  moved to `tests/lab3/` (evidence committed under `tests/lab3/evidence/`), and
  every path reference updated. `tests/helpers/check_links.py` verifies no
  relative markdown link in the flagship docs is dead.

### Tests

* **t98** — the installer lifecycle end to end, offline: a stub binary is placed
  at the canonical path with `+x`, the Psiphon state dirs are created with
  `SUDO_USER` ownership, `ouc doctor` reports the fallback ready, and uninstall
  removes the binary and state cleanly.
* **t99** — every relative markdown link in `README.md`, `BEGINNER_GUIDE.md`,
  `INSTALL.md`, `UNINSTALL.md`, `SECURITY.md` and `CHANGELOG.md` resolves to a
  real file in the tree.

### Chaos / Monkey resilience (t80–t98)

Six chaos scenarios plus the resilience regressions, all offline and all
asserting the same invariant: no unhandled traceback, no orphan process, no
deadlock, no crash.

* **t83** corrupt `state.json`, a recycled PID and a stale `rotation.lock`
  self-heal with zero tracebacks.
* **t84** SIGKILL the tunnel and the bridge; both respawn and verify.
* **t85** a squatter on `9060`/`8080` gets a typed refusal, never a blackhole.
* **t86** five parallel `ouc hop` serialise on the flock: one tunnel, one
  bridge, the rest refused.
* **t87** blacklist saturation skips burned exits and obeys
  `OUC_ROTATION_TIMEOUT`.
* **t88** CLI monkey fuzzing leaves state byte-intact with no crashes.
* **t80–t82, t89–t97** cover notice dialects, write-only daemon stdin, tunnel
  outliving its command, the tunnel→proxy guard transition, auto-resume,
  cold bootstrap, orphan reaping, and stop reaping in-flight rotations.

## 2.6.4 — an orphan stops hiding behind a stale pidfile

### Fixed

* **`ouc stop` returned early when the pidfile named nothing alive** — which is
  exactly the state a `SIGKILL` leaves behind, and exactly when an orphan is
  waiting to be reaped. `stop()` now always sweeps, **waits** for the pids it
  signalled (a sweep that fires `SIGTERM` and returns leaves a process still
  exiting when the caller checks), and escalates to `SIGKILL`. Ownership is "our
  config path appears in argv and `-config` is present", not the binary name.
* **`ouc resume --reason auto` refused for lack of a model** when no CLI flags
  were given: "cannot verify an unspecified interrupted model". The model now
  falls back through `resume_model → agent_model → test_model`.

### Tests

* **t93** (4 checks) — a pidfile-less tunnel is still reaped, and gone when the
  command returns. **t94** (3 checks) — `resume --reason auto` picks the
  verified model.

## 2.6.3 — a cold start is not a dead provider

### Fixed

* **A 45-second start budget read a cold Psiphon bootstrap as a dead provider.**
  The first start on a fresh machine spends well over that fetching the server
  list (>45 s on a real runner, then 8.1 s to a working tunnel). The start
  budget now scales and retries rather than declaring the region burned.

### Tests

* **t92** — cold-start retry: the first slow bootstrap is retried, not blamed.

## 2.6.2 — a failed escalation owns up, and stops what it started

### Fixed

* **A launch that failed left its process running.** `Psiphon.start()` returned
  `False` on all four failure paths (child exited, no `Tunnels` notice, SOCKS
  port taken during startup, port never opened) without terminating the child it
  had just spawned. With three regions out of quota that is up to three walled
  tunnels alive while `ouc hop` reports failure, each still holding the SOCKS
  port the next attempt needs. Every failure path now stops the process, removes
  the pidfile and logs the launch as not-a-tunnel.
* **A failed escalation left `active_backend` claiming Psiphon.** `ouc status`
  described traffic that was not moving. The failure path now stops the last
  walled tunnel and restores `active_backend` (and the bridge's upstream) to the
  backend recorded in `backend_before_fallback` before the escalation started.

### Tests

* `t91_chaos_every_region_walled` — every configured region is walled at once;
  the hop must fail honestly, record one attempt per region, stay inside
  `OUC_ROTATION_TIMEOUT`, leave no tunnel behind, and not claim Psiphon.
  Fails on 0115fb8, passes here.

## 2.6.1 — the daemon can resume the session it just rotated for

Found live, during Phase-4 Gap #1, on a disposable Codespace: the supervisor
detected a quota wall while Psiphon carried the traffic, escalated through
DE/US/NL, fell back to WARP, rotated two `/64`s — and then the auto-resume child
it spawned was refused by the rotation lock the same tick still held:

```
resume.log: another managed run owns recovery; refusing a duplicate
```

The wall had already been marked handled, so nothing retried: the session the
daemon had rotated for was silently dropped while the supervisor log reported
recovery. Four `pytest` cases and `t90` pin the behaviour.

### Fixed

* `ManagedRunLease.acquire(wait=)` — a foreground command still fails fast, but
  a child spawned by the supervisor's own tick waits `OUC_WAIT_FOR_RECOVERY`
  (240 s in the spawned child) for the rotation lock instead of giving up.
* `OUC_AUTO_RESUME_WINDOW` (default 900 s) replaces a hardcoded 120 s window
  that expired in the middle of a legitimate multi-region escalation.
* `supervisor_auto_resume` releases `resume.lock` when the child starts;
  leaving it to interpreter teardown fenced off every later attempt.

## 2.6.0 — the fallback survives tunnel mode

## 2.5.1 — the fallback becomes reachable on a real host

2.5.0 was written against a fake tunnel. Running it on a disposable Codespace
with the real `psiphon-tunnel-core` found five defects that the offline suite
could not see, because the fakes mirrored the same assumptions as the code.

### Fixed

* **The Tunnels notice was never recognised.** `Psiphon.start()` spawns the
  binary with `-formatNotices`, which prints
  `2026-11-14T17:55:43.156Z Tunnels {"count":1}`. The matcher only knew the
  default JSON shape `{"noticeType": "Tunnels"}`, so a healthy tunnel was
  reported as "no tunnel within 45 s" and every escalation fell straight back
  to WARP. Both dialects are recognised now, and the fake speaks the console
  dialect whenever it is invoked with `-formatNotices`, so the suite can no
  longer pass on a shape the real binary never emits.
* **A failed escalation still marked a fallback episode.** `fallback_activated_at`
  was written before the Psiphon rotation was attempted, so `status` could claim
  a fallback that never happened. Only a successful rotation records it.
* **A wall during a tunnel repair was silently dropped.** `Supervisor.tick()`
  repaired the tunnel *before* scanning opencode's log; a repair can block for a
  minute, and the first tick then ran with `baseline=True` and dismissed the
  wall as pre-existing history. The log is scanned before the tunnel check, and
  the baseline is taken once at process start.
* **The daemon handed its children a write-only stdin.** `daemonize()` pointed
  fd 0 at the supervisor log (`O_WRONLY`). `opencode` reads stdin, so every
  child died with `EBADF: bad file descriptor, read` before sending anything —
  every rotation inside the daemon came back "could not be confirmed". stdin is
  now `/dev/null`, and `run_child` only inherits fd 0 when it is readable.
* **The tunnel died with the command that started it.** `Psiphon.start()` gave
  the tunnel a stdout pipe owned by the rotating process. A `hop` that reported
  success handed over a tunnel that was dead ~50 s later (the bridge answered
  502). The tunnel now writes to `<state>/psiphon/psiphon.log` and the
  controller follows that file, so the tunnel belongs to the machine.
* Verify failures now quote opencode's last words (stdout, falling back to
  stderr) instead of a bare `exit 1`.

### Tests

`t80` (both notice dialects, and the fake must speak the console one), `t81`
(write-only daemon stdin), `t82` (tunnel outlives its rotation command).
Offline suite 65 passed / 0 failed / 11 skipped; pytest 100 passed.

## 2.5.0 — Psiphon as an automatic fallback backend

WARP stays primary. Psiphon becomes the overflow backend for when the local
`/64` pool is exhausted, so a wall no longer strands a run.

### The escalation ladder

* Every rotation path (`hop`, `run`, `resume`, `agent`, `repair`, the supervisor)
  goes through one function, so the policy lives in one place.
* **WARP first.** `rotate-keys`, then full re-registration — unchanged.
* **Escalation.** Each *failed candidate* counts toward
  `OUC_WARP_FALLBACK_THRESHOLD` (default 5). At the threshold — or when
  `warp-cli` is simply absent — the controller escalates to Psiphon inside the
  same call, with no human in the loop.
* **Return to WARP.** `fallback_activated_at` is recorded in `state.json`.
  Once `blacklist_ttl` (4 h) has elapsed, or every configured region has been
  cycled, the next rotation probes WARP again.
* **Overrides.** `OUC_BACKEND_MODE=auto|warp|psiphon` (default `auto`) and
  `ouc hop --backend warp|psiphon` for a single call.

### Psiphon rotation, done properly

* **Real bootstrap values.** The four public parameters (`SponsorId`,
  `PropagationChannelId`, `RemoteServerListURLs`, and the list's signature
  public key) are embedded. Placeholder values and a missing server list are
  what made an earlier attempt "fail to rotate": the client had no server to
  dial. `OUC_PSIPHON_CONFIG_SEED` can supply an operator config instead.
* **Not a naive restart.** A restart with the same datastore replays cached dial
  parameters and lands on the same exit. So: the datastore under
  `<state>/psiphon/data` is kept (the cached server list is what makes a tunnel
  form in 8-11 s), `DisableReplay: true` is written on every rotation, and
  `EgressRegion` advances round-robin across `OUC_PSIPHON_REGIONS`
  (default `US,DE,NL,CA,GB,FR,JP,SG,CH,AT,SE`), persisted as
  `psiphon_region_index`.
* **Lifecycle.** SIGTERM the owned PID, wait, SIGKILL if it sticks, write the
  config, spawn, and stream stdout until the `Tunnels` notice with `count >= 1`
  arrives within `OUC_PSIPHON_START_WAIT`. `SIGUSR2` is never used: in the
  ConsoleClient it dumps runtime profiles and does not move the exit.
* **Orphan reaping.** `stop()` also scans `/proc` for tunnels referencing our
  config path, the same lesson v2.4.2 learned from the bridge: a stale owner
  holding the SOCKS port makes every later tunnel look broken.

### One blacklist, two address families

* `norm_block()` normalises with `ipaddress`: IPv6 to its `/64` prefix, IPv4 to
  its `/32`. IPv6 keeps the unpadded four-group form this controller has always
  stored, so an existing `state.json` keeps matching after the upgrade.
* Both shapes share the one 4-hour TTL list and one `_spent_blocks()` view.
* **Leak guard.** A rotation probe never accepts the host's own direct public
  address as a VPN egress.

### Things that had to change with it

* **The bridge follows the active backend.** `ouc bridge --dynamic` re-reads
  `active_socks_port` from `state.json` per connection (one-second cache), so a
  mid-task fallback from WARP (`40000`) to Psiphon (`9060`) needs no restart and
  no change to opencode's `HTTPS_PROXY`.
* **The IPv6 pin is lifted for Psiphon.** `ouc pin` exists because WARP's quota
  is keyed on the `/64`; Psiphon exits are IPv4, so the pin is removed when the
  fallback takes over and re-installed when a WARP tunnel returns.
* **Ownership.** Everything Psiphon owns lives under the state dir and follows
  the v2.3.1 rules (state dir handed to `SUDO_USER`), so an unprivileged
  `hop`/`run`/`config` does not hit `PermissionError`.
* `status`, `doctor`, `config` and `rescue` report and tear down the fallback;
  `stop` and `uninstall` stop it too.

### Tests

New offline coverage (no root, no network, no real provider): `t75` block
normalisation and TTL expiry, `t76` escalation after five exhausted WARP
attempts, `t77` region round-robin plus `DisableReplay`/datastore invariants,
`t78` bridge upstream switching, `t79` `--backend` overrides. Suite:
62 passed / 0 failed / 11 skipped offline; pytest 100 passed.

## 2.4.2 — unreleased working tree

### Fixes found by testing on a fresh host

Both defects were found by running the project on a disposable Ubuntu 24.04
host and a GitHub Codespace (Python 3.14.2), not by reading the code.

* **Uninstall could leave the proxy bridge running forever.** The bridge is
  started with `start_new_session=True` so a crash in a proxy thread cannot take
  the supervisor down — which also means it survives a supervisor that was
  killed rather than shut down. `cmd_stop` returned early at "supervisor not
  running" without looking at the bridge, and `uninstall` then deleted the state
  directory that held `bridge.pid`, making the orphan unidentifiable. The result
  was a process holding `127.0.0.1:8080` with its binary already deleted, so a
  re-install either failed to bind or lost the port to the stale bridge.

  Now: `Bridge.stop()` kills the pidfile PID *and* falls back to a `/proc`
  scan matched on our port, so it works with no pidfile at all; `cmd_stop` stops
  the bridge on every path including the early return; `uninstall` stops it
  while the state dir still exists, and `uninstall.sh` adds a precise
  `pkill -f "$LIB_DIR/ouc.py bridge"` for the fallback branch that runs when
  `ouc` is already missing. Covered by new test `t74`, which asserts both the
  pidfile and the no-pidfile cases and that the port is actually free.

* **`t21` failed on minimal images.** It wrote to `/etc/sudoers.d/` without
  creating the directory, so it failed on any image without the `sudo` package
  (`debootstrap --variant=minbase`, slim CI layers) for a reason unrelated to
  what it checks. Now `mkdir -p`s first.

Suites after the fixes: **57 passed / 0 failed / 11 skipped** safe-default,
**62 / 0 / 6** with `OUC_TEST_DISPOSABLE_HOST=1`, **100 passed** pytest.
End-to-end on a fresh host: `kill -9` the supervisor, wipe the state dir,
`uninstall` → bridge gone, port 8080 closed. The same scenario on the unfixed
tree left the bridge listening, which is the bug above.

The already-unpublished 2.4.2 version/content-signature fix is retained; this
qualification does not introduce another version bump or publish a release.

### Transport resilience follow-up — implementation 89ffea8

- Shared three-additional-attempt transport policy for `agent`, `run`, and
  explicit `resume`; isolated native tool-denied secondary diagnosis, then a
  primary retry or bounded rotation verified against the original model.
- Egress/diagnostic/rotation success does not clear primary task failures;
  transport-only rotation does not mark the old block quota-exhausted.
- Proxy-safe firewall/hosts lifecycle, rotation-spacing lock/deadline cleanup,
  terminal-native-error cleanup, and established-stream timeout correction.
- Final-source 100 focused regressions; 56 safe-default groups pass, 0 fail,
  11 intentionally skipped. 128 local/96 remote simulated subprocess cases,
  4,000 randomized event streams per environment, and a 22-second idle bridge
  test. These are not a real quota exhaustion test or a ten-hour soak.
- Unchanged real MiniMax task: 4/4 in 1,192.031 s. Eight independent browser
  render cases passed; incomplete accessibility checks remain disclosed.
- Original observer failure on 86 ENETUNREACH probes preserved; separate
  read-only adjudication confirmed completion and no successful direct
  connection. No zero-attempt or blanket privacy guarantee is claimed.
- Actual Codespace installation updated from the fetched commit with config,
  native binary, Git dirty tree and registration intact. Final installed task smoke
  15.622 s; ordinary `opencode` entry smoke 11.482 s, without added `--auto`.
  The new Bash function also forwards leading native version/help flags; the
  earlier alias/argparse delivery failure is retained. Controller hash unchanged.
- The final task needed no transport recovery. Full escalation is simulated;
  two intermediate-build real retries are not completed-recovery proof.
  Genuine successful quota recovery/ten-hour live soak remain unqualified.

Current report: [transport-resilience follow-up](docs/reports/transport-resilience-follow-up.md).

### Earlier v2 qualification — historical source 6be5f5d

- Native v2 private-server/JSON launching, scoped proxies, physical cwd/PWD,
  completion/error handling, and exact-session/model continuation.
- Same-model recovery verification; explicit `verify -m`; an unspecified v2
  recovery model stops instead of silently substituting the test model.
- Foreground recovery holds the physical rotation flock, including against an
  older supervisor. Monotonic active timing and owned-process cleanup.
- Historical hop/channel and large-log cursor regressions, protected content
  guards, and the unused doctor-helper logger fix.
- 70 focused simulations pass; externally traced Codespace fixtures made zero
  Internet connects and left shared channels unchanged. Final safe-default
  suite: 55 groups pass, 0 fail, 11 deliberately excluded host-affecting tests.
- A harness fallback-file leak was contained, disclosed, and corrected. Its
  contaminated run is not quota-recovery evidence.
- Actual final-source Beam agent: 4/4 in 337.373 s. MiniMax preflight passed,
  but its full task was observer-cancelled on `provider.transport/ECONNRESET`.
  No successful genuine quota recovery or ten-hour soak is claimed.

Full single-file beginner guide and executed limits: [BEGINNER_GUIDE.md](BEGINNER_GUIDE.md).


## 2.4.1 — 2026-11-12

Two fixes and one feature, all three found by handing a **real website task to
DeepSeek** through `ouc agent` in a Codespace.

  * **A new task no longer inherits the previous journal.** Before this fix,
    starting a second, completely different task in the same account reported
    "3/3 done" in 0.44 s without doing anything, because the journal of an
    earlier run was resumed and all its steps were already marked done. The
    journal is now bound to the task text (sha256) and the work directory; a
    different pair archives the old notebook as `journal-<task_id>.json/.md`
    and starts clean. Journals written before 2.4.1 have no hash, so they are
    kept and stamped instead of being thrown away. Test: `t70`.
  * **`ouc agent -m / --model`** — pick the model for every step
    (`OUC_AGENT_MODEL` also works), instead of being stuck with the default.
  * Suite is now **58 offline tests, 0 failures**.

Measured in this release (see `TEST_RESULTS.md`): a 3-page Tailwind site built by
`opencode/deepseek-v4.1-flash-free` through `ouc agent` — **4/4 steps, 11 m 29 s,
0 quota walls**, three served files (HTTP 200), one git checkpoint.

## 2.4.0 — 2026-11-12

Built for one purpose: let an agent work for **10 hours without a human**, and
be honest about what happened afterwards.

**Resilience**
  * `ouc agent --task FILE [--max-hours 10]`: a durable journal
    (`journal.json` + readable `journal.md`), a step that was in flight when the
    process died is retried instead of lost, git checkpoint after every step.
  * `ouc watchdog`: restarts the supervisor if it died or stopped breathing
    (heartbeat older than 90 s). Installed as a 2-minute cron entry in portable
    mode; `systemd` mode gets `Restart=always`, `RestartSec=5`,
    `StartLimitIntervalSec=0`.
  * Failure taxonomy — four kinds of "no", four behaviours: quota wall (rotate +
    resume), rate limit (wait 60→120→240→480→900 s, never rotate), network
    (retry 30 s up to 10 min, never rotate), auth/model error (stop immediately).
  * Stall detection: 600 s without a log byte or CPU time → kill, retry once,
    then mark the step failed and move on.
  * Conversation recycling every 3 h / 2 MB / 40 turns (max 8), so a long run
    does not drown in its own context.
  * Guardrails: force-push, git history rewrite, `/etc/hosts`, firewall edits,
    SSH keys, package removal and `curl | sh` are refused before the run starts,
    and protected paths are audited after every step.

**Budgets, as configured for this release**
  * rotation spacing **15–20 s** (15 s + 0–5 s jitter);
  * **no limit** on walls, rotations per hour, rotations per run or resumes
    (`OUC_MAX_WALLS=0`, `OUC_ROTATE_PER_HOUR=0`, `OUC_MAX_ROTATIONS=0`,
    `OUC_RESUME_MAX=0`);
  * **60** consecutive failures before it stops (`OUC_MAX_CONSEC_FAIL=60`);
  * run length **10 h** (`OUC_MAX_HOURS=10`);
  * the "sleep until the quota window reopens" option is **removed**
    (`OUC_RESUME_WAIT_RESET` no longer exists).

**Verification** — executed, not reviewed: 57 offline tests, 0 failures; a chaos
run with 8 injected faults (all recovered, worst case 122 s) plus a 20-wall soak
with production spacing (333 s); details in `TEST_RESULTS.md`.

## 2.3.1 — 2026-11-12

Fix found by a real install in a fresh Codespace: `ouc run` / `ouc resume` hit
`PermissionError: /var/lib/opencode-unlimited/state.lock` whenever the install
was done with `sudo` (as the docs say) and the command was then run as the
normal user.

  * `install.sh` now hands the state directory to the user who invoked `sudo`
    (`SUDO_UID`/`SUDO_GID`), so the daily commands work without `sudo` while the
    root supervisor keeps full access. Re-running the installer repairs an
    already-broken ownership.
  * `StateLock` creates the lock file mode 0666, so it does not matter whether
    root or the user created it first.
  * A non-writable state directory now produces one readable line with the fix
    instead of a Python traceback (`ouc run` / `ouc resume` guard).
  * New test `t51` covers exactly this: lock mode under `umask 077`, an
    unprivileged user locking a root-owned lock file, and the honest error path.
  * Suite: 39 offline tests, 0 failures.

## 2.3.0 — 2026-11-12

### Auto-resume: hit the free limit, wait for a working block, continue the work

The feature, in the words it was asked for: *when the free limit is reached,
wait, check that the next WARP block actually works, then tell the model to
continue where it left off.*

New commands:

| command | what it does |
|---|---|
| `ouc run [-- opencode args…]` | runs `opencode run`, watches the log for the quota wall, then rotates until a block **verifies with a real request**, and relaunches the *same* session instead of a new one. Repeats up to `OUC_RESUME_MAX` times. |
| `ouc resume [-s ID] [-m MODEL] [-p PROMPT]` | the same continuation, without launching anything first: verify the current block, find another if needed, then continue. |

Design rules that are enforced, not aspirational:

1. **Never resume on an unverified block.** `rotate()` already proves every
   candidate with a real request; `rotate_until_healthy()` accepts only that.
2. **Never resume twice for one wall.** Wall counters live in `state.json`,
   and the supervisor path takes a `resume.lock` flock.
3. **Never loop forever.** `OUC_RESUME_MAX` attempts (default 3) and
   `OUC_RESUME_BUDGET` seconds (default 900) bound the whole thing, and the
   failure message says what to do next.
4. **Never invent a session.** The default continuation is `-c` (continue the
   last session in this directory) because a scraped `ses_…` id can belong to
   another directory or to opencode's title agent — which fails with
   *Session not found*. `-s <id>` is opt-in (`OUC_RESUME_USE_SESSION_ID=1`) and
   automatically falls back to `-c` if opencode rejects the id.
5. **The supervisor stays off this path by default.** `OUC_AUTO_RESUME=1`
   enables it for the background supervisor; the default off is deliberate,
   because a user sitting in front of their own opencode session would get a
   duplicate conversation.

Configuration (env or `config.json`):

| variable | default | meaning |
|---|---|---|
| `OUC_RESUME_MAX` | 3 | maximum continues per `ouc run` |
| `OUC_RESUME_BACKOFF` | 5 | seconds between failed attempts |
| `OUC_RESUME_BUDGET` | 900 | total seconds allowed for recovery |
| `OUC_RESUME_PROMPT` | built-in text | what to send; it asks for continuation, not a restart |
| `OUC_RESUME_MODEL` | from the wall line | model to continue with |
| `OUC_RESUME_USE_SESSION_ID` | 0 | continue by `-s <id>` instead of `-c` |
| `OUC_RESUME_WAIT_RESET` | 0 | if no block works, wait for the window (uses `Retry-After`) |
| `OUC_AUTO_RESUME` | 0 | let the *supervisor* resume after a wall |

### Verification

* offline suite: **38 passed, 0 failed, 0 skipped** (four new tests: resume
  after a wall, no resume without a wall, honest give-up after `OUC_RESUME_MAX`,
  and `ouc resume` verifying before continuing; plus the `-s` opt-in path).
* real end-to-end, 2026-11-12, WARP proxy mode + opencode 1.19.5: a wall was
  detected, the tool rotated to a **verified** block
  (`2a09:bac5:b042:1caa`), relaunched the session with `-c`, and the real model
  answered — `resumes=1, walls_seen=1, hops=1`, exit 0.

### Fixed

* `ouc run` no longer mislabels a failed `-s` resume as "no quota wall": the
  fallback to `-c` is explicit in the log and on stderr.
* Test harness portability: the `sys.path` entry and the default log path no
  longer hardcode `/home/user/...`.

## 2.2.0 — 2026-11-08

### Packaging (2026-11-10)

* `INSTALL.md` rewritten for 2.2.0 as one all-platform guide: Linux (systemd and
  portable), Codespaces/Docker/CI proxy mode, Windows via WSL2, macOS via
  Docker — with a glossary, a platform decision table, troubleshooting and a
  "hand this to someone else" section.
* Portability fixes in the test harness: removed a hardcoded
  `/home/user/build/...` entry from `tests/run_tests.sh`'s `sys.path`, and
  `tests/real-limit-test.sh` now writes its log to `${TMPDIR:-/tmp}` instead of
  a fixed home directory.
* Zip rebuilt; offline suite re-run after the edits: **33 passed, 0 failed,
  0 skipped**.

The same tool, on machines where you **cannot** create a TUN device and cannot
touch the firewall: GitHub Codespaces, devcontainers, unprivileged containers,
CI runners. Nothing was cut — rotation, wall detection, verification, `hop`,
`verify`, `status`, `doctor`, the blacklist and the supervisor all still run.
Only the *transport* changes: instead of capturing packets, the tunnel exposes a
SOCKS5 proxy and the tool bridges it to HTTP for opencode.

### Added

- **Proxy mode (no TUN, no firewall).** `OUC_WARP_MODE=proxy` — chosen
  automatically on `CODESPACES=true`, as non-root, when `/dev/net/tun` is
  missing, or when `iptables` is unusable ("auto"). It runs
  `warp-cli mode proxy` + `warp-cli proxy port 40000`, so WARP listens on
  `127.0.0.1:40000` and no route, TUN device or nftables/iptables rule is
  touched. `mode` and the port are re-asserted at supervisor start-up and
  before every rotation, because a fresh container comes back in the default
  (TUN) mode and mode drift is silent.
- **Embedded HTTP→SOCKS5 bridge** (`ouc bridge`, class `Bridge`): a tiny
  `HTTPS CONNECT` relay on `127.0.0.1:8080` in front of the WARP SOCKS5 port.
  Needed because opencode's HTTP client rejects `socks5://` outright
  (`UnsupportedProxyProtocol`); it accepts `http://` fine. Started by the
  supervisor, restarted on demand by `rotate()`, verified by the test suite
  with a real CONNECT request end to end.
- **Proxy-aware egress probes.** Every probe (`probe_egress`, the stdlib
  fallback, verification, `doctor`) now goes *through* the bridge in proxy
  mode. Without this a "rotation" compared the container's own IPv4 address
  with itself and reported success while nothing had changed.
- **`ouc lane` in proxy mode**: execs opencode with `HTTPS_PROXY` /
  `HTTP_PROXY` pointing at the bridge, still never touching its output.
- **Kill-switch and `/etc/hosts` pin auto-disable** in proxy mode, with the
  reason recorded in state (`no TUN, so a kill-switch would only break the
  container's own networking`). `ouc doctor` prints the same reason, so "off"
  never looks like a failure.
- **`install.sh --proxy`**, and `--portable` (no systemd unit) for containers
  where systemd is not PID 1.
- **Five new offline tests (t40–t44)** and one new live test (t45):
  proxy-mode config, rotation + verification through the HTTP proxy, a real
  HTTP→SOCKS5 CONNECT exchange, `status`/`doctor` in proxy mode, and
  "the installer never arms the firewall in proxy mode" (asserted by counting
  calls to a fake `iptables`).

### Fixed

- **A second supervisor could start after its state directory was wiped.**
  The instance lock moved from the state dir to a fixed path
  (`/run/opencode-unlimited.lock`, override `OUC_INSTANCE_LOCK`), so
  `rm -rf /var/lib/opencode-unlimited` no longer allows a duplicate daemon
  fighting over the proxy port.
- **`install.sh` no longer deletes a live WARP registration.** It checks
  `warp-cli registration show` first; the old code re-registered on every run
  and made a merely-slow reconnect look like a broken account.
- **`install.sh` stops the previous supervisor before installing.** The old
  pattern matched `ouc.py supervise`, which the portable daemon never runs as
  (it is `ouc.py start --portable`), so re-installs left two supervisors and
  two bridges behind.
- **`Firewall.installed()` returns immediately in proxy mode** — it no longer
  shells out to `iptables -C` on a machine where no guard can exist.
- **Rotation races**: `ouc hop` while the supervisor is already rotating now
  says `rotation already in progress` instead of half-running a second
  rotation.

## 2.1.0 — 2026-11-08

Everything here was found by measuring a live machine — burning the real free
tier, testing each rotation mechanism and timing it. The research write-up is
`opencode-quota-enforcement-research.md` in the parent directory.

### Added

- **IPv6 pinning** (`Pinner`, `ouc pin status|on|off`). opencode prefers
  `104.20.32.17:443` over IPv4 whenever it can, and WARP's IPv4 egress is a
  **5-address shared NAT pool** — so rotating `/64`s changed nothing for most
  users. The supervisor now keeps a managed block in `/etc/hosts` mapping
  `opencode.ai` and `api.opencode.ai` to the tunnel's Cloudflare IPv6 edge
  addresses, resolved over DNS-over-HTTPS (so the pin cannot feed back on
  itself). Verified with `ss -tnp`: with the pin, the only `:443` socket open
  during a request is `[2606:4700:10::ac42:ad95]:443`.
- **`warp-cli tunnel rotate-keys`** as the rotation path: new key pair, same
  registration, **2–4 s** end to end versus 17–25 s for
  `registration delete` + `new`. The old path is kept as an automatic fallback
  (`OUC_ROTATION_MODE=auto|keys|register`).
- **Request-verified rotation.** `verify_request()` makes one real
  `opencode run` and only reports success when opencode answers. A rate-limited
  block usually does not error — it **hangs** — so verification watches the
  opencode log while the request runs and aborts the instant a quota line
  appears instead of waiting for a timeout. When running as root the request is
  demoted to the target user first (root's `$HOME` makes `opencode run` hang).
- **`ouc verify`**: one request, honest answer, exit 0/1/2 (healthy / walled /
  could not test).
- **Spent-block blacklist with a 4 h TTL** (`OUC_BLACKLIST_TTL`, timestamps in
  `state.json`), and a fallback: if no candidate can be confirmed the last one
  is kept and `ouc hop` is suggested, rather than leaving the user on the block
  that is definitely walled.
- **Escalation ladder**: rotate-keys (up to `OUC_KEYS_ATTEMPTS`, default 4) →
  re-registration → give up online with a real error message.

### Changed

- Blacklist TTL default 24 h → **4 h**, matching the measured window.
- `ouc status` shows the pin (installed? which addresses?) and the last
  rotation (how, how long, verified?).
- `ouc stop` / `ouc uninstall` remove the pin, so `/etc/hosts` is left byte-for-
  byte as it was found.

### Fixed

- `rotate()` could return `None`, which crashed `ouc hop` with an
  `AttributeError`. It now always returns a result, and an unexpected exception
  is logged with a traceback instead of vanishing.
- A pin without a working IPv6 path would have broken `opencode.ai` entirely
  (`curl: (7)`). Installation is now conditional on a resolved IPv6 address and
  the supervisor removes the pin the moment the tunnel drops.

## 2.0.1 — 2026-11-08

Found by running the tool against **real opencode 1.19.5 traffic** until the
free-tier limit was genuinely exhausted, not by reading the code. Full
timeline in `TEST_RESULTS.md`.

### Fixed

- **`ouc status` reported a healthy kill-switch as missing** when run as a
  normal user: `iptables -C` needs root, the query failed, and the failure was
  reported as "NOT installed". The supervisor now records `guard_installed` in
  `state.json`; an unprivileged `status` shows that record and labels it,
  `sudo ouc status` still asks the kernel directly.
- **The `/64` blacklist lost its own entries.** Blocks are stored as bare
  strings (`2a09:bac5:b045:1caa`) but were re-validated with `norm64()`, which
  expected a full address, so all but the newest entry were dropped on every
  rotation. `norm64()` now accepts both forms. Symptom before the fix:
  `rotations: 10, blacklisted blocks: 0`.
- **Rotations could land you on a block that was already exhausted.** The tool
  accepted any `/64` different from the current one. Cloudflare recycles
  blocks, so late in a busy day every candidate had already been burned and a
  "successful" rotation left you limited on the very next request. Rotation now
  consults the blacklist (24 h TTL, `OUC_BLACKLIST_TTL`), rejects spent blocks
  and asks for another one; if it cannot find a fresh block it keeps the tunnel
  up and says so instead of pretending to have fixed it.

### Added

- `t23_blacklist_skips_spent_block` — deterministic offline test for the new
  behaviour (seeds a spent block, asserts the rotation skips it).
- `docs/reports/REAL-OPENCODE-TEST.md` — the real opencode 1.19.5 run, with verdict and limits.
- `tests/real-limit-test.sh` — drives real opencode traffic to the real limit
  and reports detection latency, rotation time and the resulting `/64`, all
  taken from the two logs.
- `state.json` now stores `blacklist_ts` (when each block was burned) and
  `guard_installed`.

### Real-world numbers from this session

| Measurement | Value |
|---|---|
| Wall logged by opencode → detected by the supervisor | **2 s** |
| Wall logged → fresh working `/64` | **19 s** |
| Rotation that had to reject an already-spent `/64` | 33.6 s (2 cycles) |
| Rotations during one heavy day | 20 |
| Guard lifted during repair, restored after | yes, +2 s |

### Documented limitation (not fixable here)

After ~20 rotations in one day Cloudflare had no unspent `/64` left for this
device: every candidate it returned was already burned. The tool now detects
that and reports it. Also, opencode itself retries for 88–300 s before it
prints the limit error, so the failing request stays on screen long after the
rotation has already succeeded — resending is what makes it work.

## 2.0.0 — 2026-11-08

A rewrite, not a patch. Everything below was found by running the tests in
`TEST_RESULTS.md`; the raw logs from the release run are in `tests/logs/`
(**27 passed, 0 failed, 0 skipped**).

### Removed (the things that made the original unusable)

- **All advertising.** No `~/.opencode/AGENTS.md` is created, no text or
  signature is appended to model output, and the wrapper never filters,
  pipes or rewrites a single byte. The old file is recognised by a
  base64-encoded marker (so the repository itself contains no ad text) and
  deleted on install and uninstall. There is no watchdog that puts it back.
- **The sudoers drop-in.** `/etc/sudoers.d/opencode-unlimited` granted
  passwordless root for a user-writable script. v2 installs no sudoers file
  at all and deletes the old one.
- **The systemd *user* session requirement.** v2 runs either as a root
  systemd service (no user session needed) or as a portable supervisor with
  a PID file, lockfile and rotating logs.
- **The self-restoring keeper service** and the hijacked
  `~/.local/bin/opencode` entry point.

### Fixed

- **Quota detection actually fires.** opencode 1.19 writes
  `AI_APICallError: Free usage limit reached…`; the old code only matched
  `QuotaExceeded`, so it never triggered. Both are matched now.
- **Detection is idempotent.** State keeps a byte offset plus the SHA-256 of
  the 64 bytes before it, so the same wall cannot fire twice, and a log that
  is truncated *to the same length* is still detected as rewritten. A new or
  shrunk log re-reads from zero. The first pass after a restart baselines at
  the end of the log, so yesterday's quota message no longer triggers a
  rotation on boot.
- **Rotation respects Cloudflare's timing.** `registration delete` is always
  followed by a settle wait (`OUC_SETTLE_SECONDS`, default 9, never below 8)
  before `registration new`, with bounded retries and doubling backoff
  (`OUC_REG_RETRIES`, `OUC_REG_BACKOFF`). Measured rotation: 17–20 s.
- **Cloudflare handing back the same /64** is retried as a whole cycle
  instead of failing the rotation (`OUC_SAME_BLOCK_RETRIES`).
- **The kill-switch can no longer cut you off.** The old flow blocked
  traffic with iptables and then needed the same network to repair the
  tunnel — a hard deadlock. v2 lifts `OUC_LEAKGUARD` *before* any teardown,
  reconnects, and only re-arms once a real IPv6 egress is verified. If the
  repair fails, the rules stay off, `degraded=true` is recorded and a
  `SECURITY` line is logged — your internet is never sacrificed.
- **Recovery paths that always work:** `ouc repair`, `ouc rescue` (works
  with a corrupt state file), `ExecStopPost` for crashes, `SIGTERM` handler,
  and the six commands documented in `UNINSTALL.md`.
- **`ouc hop` as a normal user** now reaches the root supervisor through a
  request/result file, with a writable fallback channel when `~/.local` is
  root-owned.
- **`mode` is recorded at install time** and auto-detected from the installed
  unit otherwise; `status`, `hop` and `doctor` share one liveness check, so a
  healthy systemd install is never reported as "portable, not running".
- **Empty /64s are never blacklisted**: an unprobeable or unknown egress is
  simply not recorded.
- **Cooldown and pending state**: a wall detected during the cooldown is
  served when the cooldown expires instead of being forgotten.
- **Corrupt `state.json`** is recovered rather than fatal.
- **Log files rotate** instead of growing without bound.
- **Installer is idempotent** — a second install keeps the same supervisor
  PID and cleans up v1 leftovers first.
- **Uninstall is complete** — unit, program, state, firewall, hop channels,
  hop fallback dir, v1 unit, v1 keeper, v1 sudoers, v1 launcher, ad file.

### Added

- `ouc status` with a `--json` mode, `ouc doctor`, `ouc config`,
  `ouc killswitch on|off|status`, `ouc repair`, `ouc rescue`, `ouc scan-once`.
- Two install modes with explicit switching: `--portable`,
  `OUC_FORCE_MODE=systemd|portable`.
- `install.sh --with-warp`, `--with-opencode`, `--wrap`, `--yes`.
- A test suite: 22 offline tests driven by deterministic fakes (no network,
  no root changes) and 5 tests against a live Cloudflare WARP tunnel.
- Documentation set: `README.md`, `INSTALL.md`, `UNINSTALL.md`,
  `SECURITY.md`, `TEST_RESULTS.md`, this file.

### Verified on the release machine

| Metric | Result |
|---|---|
| Rotation (real, automatic) | 20 s (`2a09:bac5:b044:3705` → `2a09:bac5:b044:119`) |
| Rotation (real, manual `ouc hop`, unprivileged user) | 16.9 s (`2a09:bac5:b042:154b` → `2a09:bac5:b045:3705`) |
| Recovery from a destroyed tunnel under an armed guard | 38 s, guard re-armed automatically |
| Settle wait enforced | 9 s, zero rejected deletions |
| Wrapper byte-transparency | identical SHA-256, including a missing trailing newline |
| Test suite | 27 passed, 0 failed, 0 skipped |
