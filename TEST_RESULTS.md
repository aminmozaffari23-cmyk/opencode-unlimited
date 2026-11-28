# TEST_RESULTS.md — current qualification and historical releases

## v2.7.2 — Bundled strict-TLS Riseup userspace proxy

Code commits `44973be` and `08e6cd4`; measurements from a fresh disposable
GitHub Codespace on 2026-11-28. The Codespace was deleted after the run. No
credentials, private keys, or tokens were written to the repository or logs.

### Offline suite

```
OUC_TEST_DISPOSABLE_HOST=1 sudo -E bash tests/run_tests.sh --offline
→ 96 passed / 0 failed / 6 skipped
```

The 6 skips are destructive real-WARP tests excluded from the offline run.
`tests/t107_riseup_backend.py` contributes 28 passing tests as root (20
unprivileged, 8 root-only), including the post-exec sing-box PID, orphan
cleanup, the bundled helper's cached `--check`, and the derived TLS name in
status. `tests/t108_riseup_proxy_helper.py` contributes 19 tests: profile
mapping, strict-TLS patch invariants, the `with_openvpn` self-check, the Go
unit tests, and the checksum-pinned prebuilt path. The suite scrubs inherited
proxy variables first, so a shell that already has OUC's bridge exported cannot
turn a tunnel-mode launch-env assertion into a false failure.

### Live userspace hop

Built from the pinned sources with `helpers/riseup-proxy/build.sh` and run with
no root and no `/dev/net/tun`:

```
helper --check                    → tags: with_openvpn
direct egress                     → 51.143.4.82
SOCKS5 egress                     → 51.159.198.48 (Riseup)
proxied HTTPS                     → 200
DNS                               → exchanged through the pushed 10.42.0.1
wrong CA                          → x509: certificate signed by unknown authority
wrong-CA SOCKS5 request           → failed closed; no direct fallback
```

The tunnel established to the Riseup gateway over UDP with strict certificate
verification. The direct address never appeared in the proxied response, and
the bad-CA profile carried no traffic at all.

### opencode-free-pi integration

```
npm run check                         → OK
npm test                              → 90 passed / 0 failed
node --test test/bridge.test.mjs      → 9 passed / 0 failed
setup-ouc-user.sh                     → installed OUC 2.7.2 as uid 1000,
                                        built the Riseup helper, applied the
                                        Psiphon 2.7.x patches, started Psiphon
                                        proxy egress 142.93.191.247 (direct
                                        51.143.4.82)
ouc hop --backend riseup              → rotated in 4.5s to 51.159.198.48
                                        with no root and no TUN
ouc status                            → active_backend riseup, TLS name
                                        vpn02-par, generated config 0600
```

The unprivileged installer kept Psiphon as the pinned backend, copied the
helper under `~/.local/share/opencode-unlimited/helpers/riseup-proxy`, and
defaulted `OUC_RISEUP_MODE=proxy` on the no-root host. The `status` crash found
by this run (the helper availability cache was initialized on `Config` instead
of `Riseup`) was fixed in `08e6cd4` and is covered by `t107`.

## v2.7.1 — Riseup proxy mode

Code commit `a7993cc`; measurements from a disposable GitHub Codespace on
2026-11-28. The Codespace was deleted after the run. No credentials were
written to the repository or logs.

### Offline suite

```
OUC_TEST_DISPOSABLE_HOST=1 sudo -E bash tests/run_tests.sh --offline
→ 95 passed / 0 failed / 6 skipped
```

The 6 skips are destructive real-WARP tests excluded from the offline run.
`tests/t107_riseup_backend.py` contributes 23 passing tests as root. Without
root, 15 pass and the 8 root-only cases skip. The unprivileged set includes a
portable user-level supervisor started with no sudo, a full
`ouc hop --backend riseup` through the fake userspace helper, and a clean stop.
When the suite itself runs as root, that case demotes its child to the
checkout owner so it still exercises the no-root path.

### Chaos and integration

```
bash tests/chaos.sh                 → 8/8 scenarios recovered
opencode-free-pi npm test           → 90 passed / 0 failed
node --test test/bridge.test.mjs    → 9 passed / 0 failed
setup-ouc-user.sh --install-only    → applied the Psiphon-pinned and
                                      server-list patches to ouc.py 2.7.1
```

### Scope

Proxy mode is qualified offline with a fake helper. It has not been qualified
against a production userspace engine because none is bundled: the tested
prototype fails open on TLS verification. No new live Riseup hop was run for
2.7.1; the live TUN measurement below is from 2.7.0, and the 2.7.1 TUN path is
covered offline by the root `t107` cases.

## v2.7.0 — Riseup third backend and rotation/bridge hardening

Code commit `519031e`; measurements from a disposable GitHub Codespace on
2026-11-28. The Codespace was deleted after the run. No credentials were
written to the repository or logs.

### Offline suite

```
OUC_TEST_DISPOSABLE_HOST=1 sudo -E bash tests/run_tests.sh --offline
→ 95 passed / 0 failed / 6 skipped
```

The 6 skips are destructive real-WARP tests excluded from the offline run.
`tests/t107_riseup_backend.py` contributes 16 passing tests: provider-document
parsing, OpenVPN config/certificate validation, the real SOCKS5 relay with
numeric and ATYP=3 targets, gateway cycling, `status`/`doctor`/`stop`,
failed-rotation recovery, Psiphon-to-Riseup handover, contended hops, and
proxy-environment scrubbing. These are offline fixtures, not live provider
proof.

### Chaos

```
bash tests/chaos.sh
→ all 8 scenarios recovered
```

| scenario | result | recovery |
| --- | --- | --- |
| three quota walls in a row | PASS | 10s |
| supervisor killed with -9 | PASS | 0s |
| state.json + journal corrupted | PASS | 1s |
| step abandoned mid-flight | PASS | 0s |
| rate limit (no rotation) | PASS | 60s |
| network outage (no rotation) | PASS | 3s |
| model call goes silent | PASS | 6s |
| auth error stops honestly | PASS | 1s |

### opencode-free-pi 429 integration

```
node --test test/bridge.test.mjs
→ 9 passed / 0 failed
```

The passing set includes “a free-tier 429 rotates egress and retries in a fresh
session” and “a free-tier failure delivered as a session event rotates and
retries”. The test uses the existing fake `ouc` integration, so it proves the
bridge's rotation/retry contract without consuming real free-tier quota.

### Live Riseup hop

In the disposable Codespace, with OpenVPN installed there and `OUC_VERIFY=0`:

```
host direct: 4.155.45.98
ouc hop --backend riseup --wait 180
→ new block: 51.159.198.48/32
→ backend: riseup, gateway vpn02-par.riseup.net (Paris)
→ ✓ rotated in 4.15s
bridge egress: 51.159.198.48
relay egress: 51.159.198.48
```

The hop proves a real OpenVPN tunnel and userspace SOCKS5 relay, not a model
request: verification was disabled to avoid spending quota. The backend detects
OpenVPN but does not install it; the disposable Codespace installed it for this
check. Gateway cycling and failure recovery are covered offline, not by this
single live gateway.

## v2.6.5 — dual-engine (WARP + Psiphon), qualified live

The current release. Every number below was measured, not typed in by hand.

### Offline suite

```
bash tests/run_tests.sh --offline
→ 89 passed / 0 failed / 11 skipped
```

The 11 skips comprise five legacy installer tests requiring explicit disposable-host
permission and six destructive real-WARP tests excluded from the offline run. New in this release: `t98` (installer wires up
`psiphon-tunnel-core` end to end, offline stub) and `t99` (markdown
link-integrity check across the flagship docs), and `t100` (persistent PTY
stand-in across cross-port and same-port route changes). `t105` exercises local
bridge-log rotation and privacy, and `t106` injects local datastore/state faults
and mixed concurrent CLI work. These tests do not constitute live provider proof.
The killed-bootstrap fault uses a sleep stand-in, not a real tunnel bootstrap.
The telemetry-error unit test uses a very small limit, so its oversized-record
short circuit may prevent the patched `os.open` failure from being exercised;
it does not establish live ENOSPC/EACCES behavior.

### pytest suite

```
python3 -m pytest tests -q
→ 129 passed, 16 subtests passed
```

### Fresh forensic verification: disposable Actions run 43824245505

[Run 43824245505](https://github.com/aminmozaffari23-cmyk/opencode-unlimited/actions/runs/43824245505), at `7bbeab5`, passed on a fresh hosted runner. The retained [reverse lifecycle](tests/lab3/evidence/43824245505/live_reverse_lifecycle.json) shows automatic TTL return from Psiphon `192.241.163.32` to WARP `2a09:bac5:c82d:2832::401:8`, and a deliberately stopped-WARP return bouncing to verified Psiphon `146.185.143.64` with refreshed fallback activation. This does not establish every WARP failure mode.

The successful controlled duplicate trial recorded `95.85.3.108/32` as the duplicate and verified `172.233.51.123/32` after cache bust. It recorded PID 9432 before and 9981 after, sampled PIDs 9432, 9867 and 9981 during the operation, and observed the backup while present. A prior failed cache-bust trial is retained in the same artifact. Samples are observations, not proof of non-overlap or a complete process history.

The [four-turn PTY evidence](tests/lab3/evidence/43824245505/pingpong_4turn_live.json) records the same OpenCode PID 11899, recalled token, WARP→Psiphon→WARP→Psiphon egress and correct advancing epochs 9–12. Correlated bridge events include nonzero byte counts and drains on the first three transitions. The isolated UID direct-connect negative control and [teardown](tests/lab3/evidence/43824245505/t4-teardown.json) are retained. The [audit](tests/lab3/evidence/43824245505/audit.txt) reports 18/18 core and 6/6 chaos checks, but its parallel-hop check counted two bridge processes despite one listener; it therefore does not prove at most one bridge process at every instant. Periodic socket/process sampling can miss short-lived events.

### Live reverse lifecycle and four-turn TUI: disposable Actions run 43819127051

[Run 43819127051](https://github.com/aminmozaffari23-cmyk/opencode-unlimited/actions/runs/43819127051)
completed successfully against the committed controller `f86b68a` on a fresh
hosted runner. Its [audit](tests/lab3/evidence/43819127051/audit.txt) reports
**18/18 core checks and 6/6 chaos checks**. The 18 include baseline/code
identity checks and Gap #1/#2 functional checks; they are not 18 independent
host-preservation checks. Teardown recorded no Psiphon, bridge or controller
processes/listeners and no guard rules.

The [reverse lifecycle](tests/lab3/evidence/43819127051/live_reverse_lifecycle.json)
recorded an **unforced** short-TTL return from Psiphon to verified WARP egress
`2a09:bac1:76a0:8628::281:a`, with the Psiphon listener stopped. In the next
case the runner deliberately stopped `warp-svc` to make the automatic WARP
attempt fail; the controller recovered through verified Psiphon
`172.235.168.66/32` and refreshed `fallback_activated_at` from `1794811749`
to `1794811818`. This proves the measured service-unavailable bounce; it does
not separately prove every possible WARP quota-exhaustion failure mode.

For the cache test, the harness **explicitly marked previously measured real
provider /32s as spent** and set later-pass progress; it did not inject fake
provider addresses. Two intermediate attempts hit free-usage limits. On trial
5 the controller recorded duplicate `172.235.168.66/32`, a successful clean
bootstrap and a verified fresh `92.5.236.193/32`; the post-trial listing had no
backup directory. The trial captured the post-hop tunnel PID `6828` but the
pre-hop pidfile was absent after the preceding failure. It does not provide a
complete before/after PID chain or a snapshot of the backup while it existed.

The [four-turn interactive run](tests/lab3/evidence/43819127051/pingpong_4turn_live.json)
used real OpenCode PID **7320** throughout WARP → Psiphon → WARP → Psiphon,
and recalled the seeded token on turns 2–4. Measured egress addresses were
`2a09:bac5:d2a1:2e28::499:6b`, `45.79.208.50/32`,
`2a09:bac5:d2a4:15e1::22e:45`, and `164.92.191.85/32`. `ss` process-tree
samples and bridge JSONL correlate the observed turn sockets; the Psiphon
turn-2 close carried 37,272 bytes up / 15,860 down, the returning WARP close
38,041 / 5,937, and turn-4 Psiphon close 38,217 / 6,157. The first three
route transitions produced correlated drains; the UID-scoped direct curl
negative control failed as expected.

**State/epoch qualification:** the four-turn harness initially repointed the
bridge to WARP after the prior Psiphon phase, but did not clear or refresh the
saved `current` field. Consequently its first WARP epoch retained the previous
Psiphon IPv4 `92.5.236.193`, even though the separately measured WARP egress
was IPv6. The epoch backend, port and hop counter advanced on transitions, but
this run does **not** prove that the initial WARP epoch's address field was
correct. Also, the historical chaos audit's bridge count was reported as `2`
while its listener criterion passed; it is not an independent proof that at
all instants only one bridge process existed. Counters are encrypted bytes, not
TLS plaintext, and changes can interrupt in-flight requests.

### Interactive reverse ping-pong: disposable Actions run 43814088627

[Run 43814088627](https://github.com/aminmozaffari23-cmyk/opencode-unlimited/actions/runs/43814088627)
passed on a fresh hosted runner with one real OpenCode TUI process, PID **4845**,
across WARP → Psiphon → WARP. The token was recalled on the second and third
turns; the forced CLI WARP return succeeded and the Psiphon listener stopped.
Egress was `2a09:bac5:9f22:32b4::50d:67` → `192.241.155.6/32` →
`2a09:bac1:76a1:5e78::39d:4b`. Kernel `ss` correlated the TUI process tree's
loopback socket to bridge CONNECT ports: Psiphon `48362` (drained, 36,595
bytes up / 6,879 down) and returning WARP `39778` (36,780 up / 10,869 down).
Teardown recorded no tunnel, bridge, controller or guard rules. Full captured
[evidence](tests/lab3/evidence/43814088627/pingpong_live.json) includes
socket samples, bridge events, screen captures and teardown.

The earlier [run 43812441685](tests/lab3/evidence/43812441685/pingpong_live.json)
failed before starting the TUI because its WARP preflight encountered free
usage limits; its evidence is retained. The four-turn PTY and duplicate /32
cache-bust tests are **offline simulations**. This live run does not establish
a live cache bust or an automatic failed-return bounce, nor uninterrupted
in-flight requests during a route change.

### Interactive TUI socket forensics: disposable Actions run 43800873631

[Run 43800873631](https://github.com/aminmozaffari23-cmyk/opencode-unlimited/actions/runs/43800873631)
used OpenCode 1.19.5 in tmux under an isolated account. Actual OpenCode PID
**5064** was alive and unchanged across the hop. Kernel `ss` identified its
outbound loopback sockets; the bridge JSONL correlated them by client port:

* WARP `opencode.ai` tunnels `127.0.0.1:43374` and `:43376` used SOCKS
  **40000** and emitted epoch-drain and byte-counted close events.
* WARP service was stopped, port **40000** was no longer listening, the product
  `OUC_LEAKGUARD` reported proxy mode, and a stricter owner-scoped IPv4/IPv6
  non-loopback reject was inserted ahead of established-connection exceptions.
  A direct curl under the TUI UID failed (exit 7). This isolation was scoped to
  that account; the runner and Psiphon daemon retained network access.
* During Turn 2, `ss` identified PID 5064 at `127.0.0.1:51888 → :8080`.
  The bridge recorded a fresh `opencode.ai` CONNECT to SOCKS **9060** at the
  new epoch, then a close with **36,753 bytes up / 5,856 down**. The captured
  screen shows the recalled token. Bridge egress changed from WARP
  `2a09:bac5:b1ba:26be::3dc:3b` to Psiphon `162.243.139.135/32`.
* Teardown reported no Psiphon or bridge processes, listening ports, or guard
  rules. The raw screen, firewall dump, socket/process samples, JSONL lifecycle
  events and summary are in `tests/lab3/evidence/43800873631/`.

These counters measure encrypted bytes on the correlated CONNECT tunnel, not
the decrypted HTTP request. The time-window, target, socket attribution,
isolation and on-screen response together support the measured Turn 2 route;
they are not a TLS plaintext trace or a guarantee for every future client.
Earlier failed startup, quota and attribution attempts are retained in their
own evidence directories. `t100` also checks structured connect, drain and
byte-counted close events for cross-port and same-port transitions.

**Telemetry privacy:** bridge lifecycle JSONL defaults to
`/var/lib/opencode-unlimited/bridge-events.jsonl` (override with
`OUC_BRIDGE_LOG`). It contains destination hostnames, loopback client ports,
route epochs, timestamps and byte counts, but not TLS payloads. Files are
created with mode `0600`. `OUC_BRIDGE_LOG_MAX_BYTES` defaults to 5 MiB and
`OUC_BRIDGE_LOG_BACKUPS` defaults to 2; a nonpositive maximum disables size
rotation. `OUC_BRIDGE_LOG_REDACT=1` hashes target hostnames with SHA-256;
these unsalted hashes can still reveal guessable hostnames. The same settings
are available as `bridge_log_max_bytes`, `bridge_log_backups`, and
`bridge_log_redact` in `config.json` and are shown by `ouc config`. Logging is
best-effort: filesystem failures may lose telemetry but must not stop a relay.

### Real interactive TUI: separate disposable Actions run

Run [43796201166](https://github.com/aminmozaffari23-cmyk/opencode-unlimited/actions/runs/43796201166)
launched OpenCode 1.19.5 in an interactive tmux PTY with the HTTP proxy pointed
at the OUC bridge. PID **4753** remained alive and unchanged across the hop.
The first model reply and the token recalled on the second turn are visible in
`tests/lab3/evidence/43796201166/tui_turn2.txt`. The bridge egress probe changed
from `2a09:bac5:c82c:32aa::50c:66` (WARP) to `206.81.0.180/32` (Psiphon),
and the recorded route epoch advanced from WARP port 40000 to Psiphon port
9060. The hop succeeded on its first attempt.

**Limit:** The run did not independently attribute the second model request to
a particular CONNECT socket, so it does not prove whether OpenCode opened a
fresh CONNECT or which socket carried that turn. The egress probe verifies the
bridge route separately, not the TUI request itself. Closing obsolete tunnels
can interrupt an in-flight response; client retry behavior is not guaranteed.
The initial run [43795643573](https://github.com/aminmozaffari23-cmyk/opencode-unlimited/actions/runs/43795643573)
failed before its first turn because the harness sent keys before the input
screen was ready; its failure evidence is retained alongside the successful run.

The 83/0/11 offline measurement preceded a final small change to t90's second
lock-holder synchronization; the revised t90 was rerun in isolation and passed.

### Live verification (fresh disposable root runner)

GitHub Actions run **43736082698** — a fresh, ephemeral root runner, all steps
green, 31m31s. The audit reads only the pulled evidence
(`tests/lab3/evidence/43736082698/`, 11 JSONs):

```
python3 tests/lab3/audit.py
→ 18/18 core checks passed (6/6 chaos checks)
```

What the live run proved:

* **Gap #2 (kill-switch + tunnel→Psiphon transition):** the guard armed in
  tunnel dialect (19 rules), escalated to Psiphon (proxy dialect, pin lifted,
  egress `161.35.185.120` ≠ host), verified with zero deadlock in 4.66 s,
  returned to WARP (guard re-armed, pin re-installed), and `ouc rescue`
  restored the exact baseline (`hosts_matches_baseline`,
  `iptables_matches`, `ip6tables_matches`). Teardown left zero guard rules,
  zero TUN devices, zero stray processes.
* **Gap #1 (unattended Psiphon→Psiphon recovery):** a seeded session
  (`ses_e1feed8f3ffeDixT8hqn3qAOzs`) hit a wall on region 1; the controller
  blacklisted `164.92.178.241/32`, advanced to region 2 (`167.99.133.18/32`),
  rewrote the config with `DisableReplay: true`, restarted, verified through
  the bridge, and **resumed the same session with the same token** —
  `rotated_unattended=True`, `recalled=True`, zero human intervention.
* **Chaos/Monkey (6/6):** SIGKILL respawn, port-squatter typed refusal,
  corrupt-state self-heal (0 tracebacks), 5-way hop stampede serialised to one
  tunnel + one bridge, blacklist saturation bounded by the rotation budget,
  and CLI monkey fuzzing with byte-intact state.

Full narrative: **`docs/reports/REAL-OPENCODE-TEST.md`** and the generated
status doc **`docs/reports/PHASE4-STATUS.md`**.

---

## Unreleased 2.4.2 / OpenCode 2.2.7

Read [the single beginner guide and full qualification record](BEGINNER_GUIDE.md).
Machine-readable evidence: [tests/qualification/v2-results.json](tests/qualification/v2-results.json).

- Final safe-default run: **55 groups passed, 0 failed, 11 skipped** (five
  legacy host-affecting installer groups plus six destructive real-WARP groups).
- **70 focused tests** are nested inside one group, not 70 extra outer groups.
  All 70 also passed on the Codespace under tracing: no Internet-family
  connect attempts, unchanged shared channels, installed hops 94 -> 94.
- Same product source earlier passed all 60 compatibility groups in a
  disposable local sandbox before the additional installer safety gate.
- Real final-source Beam task: **4/4, 337.373 s**. Real shell cwd, manual
  session memory, scoped routing, native lane, and benign `429K` checks passed.
- MiniMax selected-model preflight passed; full task **did not finish**:
  a real transport reset was observed and the safety observer cancelled it.
  This was not a quota observation or a successful retry/recovery test.
- Four desktop axe audits reported zero confirmed violations but retained
  incomplete contrast checks; no WCAG certification is implied.
- The earlier harness fallback leak and its additional operational rotations
  are preserved as an incident, not hidden or counted as passing qualification.
- Source/configuration/protected signatures and 17 original notebooks/reports
  matched the backups; corrected tests added no installed rotations. Existing
  installation not replaced. Genuine quota recovery and ten-hour operation
  remain unqualified.

## Historical results below — not current v2 certification


Everything below was **executed on a real machine**, not reviewed on paper.
The 2.0.1/2.1.0 tunnel-mode results are kept further down as history.

## 2.4.1 — a real website task given to DeepSeek through `ouc agent`

The question this answers: **can the agent do a real, non-trivial job on a real
machine with a real model?** Not a toy prompt — a full three-page site.

| Item | Value |
|---|---|
| Machine | GitHub Codespace `laughing-space-guide-xrpxwxgxqwq6fqrp` (Ubuntu 24.04, 2 vCPU) |
| Build | `opencode-unlimited 2.4.1`, proxy mode, WARP egress `2a09:bac1:76a0:830::57b:13` |
| Model | `opencode/deepseek-v4.1-flash-free` (the only DeepSeek in `opencode models`) |
| Command | `ouc agent --task task.txt --dir /workspaces/warpwave-site --max-hours 1 -m opencode/deepseek-v4.1-flash-free` |
| Result | **4/4 steps done, 11 m 29 s**, 0 quota walls, 0 rotations, 0 resumes |
| Product | `index.html` 32 419 B · `about.html` 32 248 B · `styles.css` 3 124 B |

Step times (from the journal, milliseconds not rounded):

```
1  done  626s   build index.html (entire landing page)
2  done   16s   add styles.css
3  done   19s   add about.html
4  done   28s   verify its own work
```

Everything was written during step 1; the later steps were small edits and the
self-check. Served from the Codespace with `python3 -m http.server`:

```
index: 200 32419B
about: 200 32248B
css:   200 3124B
```

The model's own verification (its words, cut to the facts): Tailwind CDN at line
20 of both pages, `styles.css` at line 26, 3 sections on each page, sticky navbar
with 4 links + CTA, hero with 2 buttons and a gradient, 3 feature cards with
inline SVG, 3 pricing tiers with the middle one highlighted, 4 footer columns,
a 4-person team grid, a 6-item `<details>/<summary>` FAQ, dark-mode toggle,
45 `aria-*` attributes, no external images. It also declared its own caveats:
"verification was static (file inspection); I did not open the pages in a
browser" and "the hero and mission sections lack explicit `id`s".

### The bug this run found (and 2.4.1 fixes)

The first attempt finished in **0.44 s** reporting `steps: 3/3 done`, having
done nothing. Cause: the journal of an earlier run in the same account was
resumed, and every step in it was already `done`, so the new task matched
nothing to do. Fixed: the journal is now bound to `sha256(task text)` +
work directory; a mismatch archives the old notebook (`journal-<id>.json/.md`)
and starts clean. Regression test `t70`.

### What this does not show

* One task, one model, 11 minutes. It is not a 10-hour run, and it did not hit a
  quota wall, so the rotation path stayed idle (it is covered by `t46`–`t62`
  and the chaos run in the 2.4.0 section above).
* Rendering was never checked in a browser by the model or by me; the pages were
  validated structurally (HTTP 200, element counts, link targets) and then made
  self-contained for a visual look in the workspace copy.

## 2.4.0 — unattended runs: what was actually executed

Goal of this version: an agent that works for **10 hours** without a human.
Everything below was run, on this machine or in the Codespace named; nothing is
a paper review.

| Item | Value |
|---|---|
| Offline suite (sandbox, this host) | **57 passed, 0 failed, 0 skipped** (242 s) |
| Suite in a fresh GitHub Codespace | 7 representative new tests, **7/7 pass** |
| Chaos run, 8 injected faults | **8/8 recovered** (worst case 122 s) |
| Soak: 20 consecutive quota walls, production spacing | **PASS, 333 s**, step finished |
| Real agent run in the Codespace (real opencode 1.19.5) | **3/3 steps in 30 s**, 3 git checkpoints |
| Watchdog after `kill -9` in the Codespace | **restarted in 0.27 s** |

### The chaos run (measured recovery times)

```
scenario                                  result   recovery
three quota walls in a row                PASS     12s     (39s with production spacing)
supervisor killed with -9                 PASS     0s      (1s with production spacing)
state.json + journal corrupted            PASS     3s
step abandoned mid-flight                 PASS     1s
rate limit (no rotation)                  PASS     122s    (60s + 60s backoff, by design)
network outage (no rotation)              PASS     3s
model call goes silent                    PASS     7s
auth error stops honestly                 PASS     1s
20 consecutive walls (soak)               PASS     333s
```

Command: `bash tests/chaos.sh` and `OUC_CHAOS_GAP=1 bash tests/chaos.sh --soak 20`.

### The real agent run (Codespace, 2026-11-12 08:39 UTC)

```
$ ouc agent --task task.txt --dir /workspaces/agent-demo --max-hours 1
  ouc agent — 3 step(s), limit 1h, 0 consecutive failure(s) so far
  ✓ step 1 done (7s)
  ✓ step 2 done (8s)
  ✓ step 3 done (6s)
  stopped: done
  steps: 3/3 done · walls 0 · rotations 0 · resumes 0
  report: /home/codespace/.local/state/opencode-unlimited/run-report-20261112-083945.md

$ git log --oneline
cb81ab8 agent checkpoint: step 3 done
05acd52 agent checkpoint: step 2 done
fbd6b64 agent checkpoint: step 1 done
f072746 seed
```

The three steps were real model work (writing `hello.py`, running it, writing
`SUMMARY.md`), not echo commands. Zero quota walls in a 30-second run, as
expected — the resume path was exercised by the tests, not by this run.

### What this does **not** claim

* **No 10-hour run has been executed yet.** The longest continuous run of the
  agent so far is the 30-second, 3-step run above; the longest sustained
  rotation sequence is the 20-wall soak (333 s). A real multi-hour soak is the
  next step, not a finished result.
* The Codespace has **no `cron`**, so the 2-minute watchdog could not be
  installed there — the installer said so out loud ("no crontab: no watchdog").
  On that machine the watchdog must be run from the user's own loop; on a normal
  Linux host the cron entry is installed automatically.
* Rate-limit and network behaviours are proven with simulated log lines, because
  provoking a real 429 or dropping a real uplink is not something this session
  could do safely.
* `systemd` restart settings (`Restart=always`, `RestartSec=5`,
  `StartLimitIntervalSec=0`) were installed and inspected, not tested by killing
  a unit on a systemd host.

## 2.3.1 — fresh GitHub Codespace, full install, real requests

This section answers one question: **does a person who clones the private repo
into a brand-new cloud machine get a working install?** Not "does it look
right" — the suite was executed there, and opencode really answered through
the tunnel.

| Item | Value |
|---|---|
| Date of the run | 2026-11-12 |
| Machine | GitHub Codespace `basicLinux32gb` (2 vCPU / 8 GB), Ubuntu 24.04.5, user `codespace` |
| Code | `github.com/aminmozaffari23-cmyk/opencode-unlimited` @ `main` (private) |
| Cloudflare WARP | `cloudflare-warp` 2026.8.2115.0, `warp-svc` from apt, `mode proxy`, `proxy port 40000` |
| opencode | 1.19.5 (`~/.opencode/bin/opencode`, installed inside the Codespace) |
| Install command | `sudo bash install.sh --proxy --portable` |
| Offline suite | **39 passed, 0 failed, 0 skipped** |
| Real requests | `ouc hop` (rotation), `ouc verify` (verification), `ouc run` (end-to-end answer) |
| Harness fix included | `OUC_WARP_MODE=warp` forced in the test sandbox, `install.sh --systemd` |

```
results: 39 passed  0 failed  0 skipped        # bash tests/run_tests.sh --offline
```

### The honest story of this run (including the two failures)

1. **First attempt: 33 passed / 5 failed** (t10, t11, t15, t19, t27). Diagnosis:
   every test runs inside `sb()`, which inherited the Codespace's own
   `CODESPACES=true`. `Config._resolve_warp_mode()` therefore chose proxy mode,
   so the pin / kill-switch / repair assertions tested a code path that is
   deliberately disabled in proxy mode and silently did nothing (t27 reported
   `"enabled": false` and wrote no `27-pin.log`). Running the suite with `sudo`
   changed nothing — `CODESPACES` is still set. **Harness artifact, not a product
   bug.** Fix: `sb()` exports `OUC_WARP_MODE=warp`; `install.sh` grew a
   `--systemd` flag so t19 can force a unit on a machine that normally would use
   portable mode.
2. **Then `ouc run` crashed** with
   `PermissionError: [Errno 13] /var/lib/opencode-unlimited/state.lock`. That one
   was **real**: the installer runs as root and left the state directory
   root-owned, while `ouc run` runs as you. Fixed in this version (installer
   hands the state dir to `SUDO_UID`, lock file is created 0666, and the failure
   is now one readable line instead of a traceback — test `t51`).
3. **After both fixes, in the Codespace:** 39/0/0, and the real request answered.

### Live evidence (Codespace, 2026-11-12 ~07:35–07:45 UTC)

Installer:

```
✓ state dir owned by codespace — daily commands work without sudo
✓ warp mode: proxy (no TUN) — SOCKS5 127.0.0.1:40000
✓ http bridge: http://127.0.0.1:8080 (opencode uses it)
✓ supervisor: running
```

One real rotation, then a verification that is a real model request — not a
`curl` probe:

```
$ ouc hop
  old block: 2a09:bac5:cbbd:1d37
  new block: 2a09:bac5:cbbc:154b
  ✓ rotated in 11.29s — resend your message

$ ouc verify
{"ran": true, "ok": true, "walled": false,
 "detail": "opencode answered on the new block",
 "model": "opencode/flint-40b-free",
 "ipv6_egress": "2a09:bac5:cbbc:154b::21f:6d"}
```

The end-to-end path a user actually takes (`ouc run` = opencode + supervision,
traffic through the local bridge to WARP):

```
$ ouc run -- "Reply with exactly: CSPACE-OK"
  ouc run — opencode under supervision (auto-resume x3)
> build · big-pickle
CSPACE-OK
```

Blocks used in this session (all fresh, all real): `2a09:bac5:cbbd:1d37` →
`2a09:bac5:cbbc:154b` → (supervisor rotation) `2a09:bac5:cbb9:3228`.

### What this run does *not* claim

- The wall was never hit in the Codespace, so the auto-resume path there ran
  only through the fake-opencode tests (`t46`–`t50`), not against a real quota
  wall. The real wall → resume evidence is the 2.3.0 live run below.
- TUN mode, the kill-switch and the IPv6 pin are **not** exercised in a
  Codespace by design: there is no usable TUN and no `CAP_NET_ADMIN` there.
  They are covered by the offline tests with forced `OUC_WARP_MODE=warp`.
- Rotation latency in a Codespace (11.3 s for `ouc hop`) includes the proxy
  re-connect wait; the sandbox measured 0.7–1.0 s for the same operation.

## 2.2.0 — proxy mode (no TUN), verified live

| Item | Value |
|---|---|
| Date of the run | 2026-11-08 |
| Host | Debian GNU/Linux 13 (trixie) container, IPv6 enabled, **no firewall changes** |
| Python | 3.13 (stdlib only) |
| Cloudflare WARP | `warp-cli` 2026.8.2115.0, `warp-svc` active, `mode proxy`, `proxy port 40000` |
| opencode | 1.19.5 (`~/.opencode/bin/opencode`) |
| Install command | `sudo bash install.sh --proxy --portable` |
| Offline suite | **33 passed, 0 failed, 0 skipped** (`--offline`, 152 s) |
| Live proxy test | **t45 PASS** — rotation proved by a real request through the HTTP bridge |
| Raw evidence | `tests/logs/` (`runner.t4*.log`, `41.raw`–`45.raw`, `runner.FINAL.log`) |

```
results: 33 passed  0 failed  0 skipped        # bash tests/run_tests.sh --offline
PASS t45_real_proxy_rotation                   # bash tests/run_tests.sh --select=t45
```

### What the live run actually showed

Installer, on a container where TUN and iptables are off-limits:

```
✓ proxy mode (no TUN needed): WARP SOCKS5 + local HTTP bridge
✓ warp tunnel: connected
✓ supervisor: running (pid 14467)
✓ warp mode: proxy (no TUN) — SOCKS5 127.0.0.1:40000
✓ http bridge: http://127.0.0.1:8080 (opencode uses it)
✓ kill-switch: off (disabled at install time)
```

One manual rotation, measured end to end (`t45`, 2026-11-08 18:13 UTC):

```
old block: 2a09:bac1:76a0:dba8
new block: 2a09:bac5:b044:1caa
✓ rotated in 12.52s — resend your message
last_rotation.ok=true verified=true
egress after rotation, through the HTTP bridge: 2a09:bac5:b044:1caa::2db:f2
```

An automatic rotation, triggered by a genuine quota line written into
opencode's own log, was picked up and completed without a human:

```
rotation start (quota-wall); egress=2a09:bac5:b042:3705::57b:4
WARN rotate-keys#1: 2a09:bac1:76c0:dba8 did not restore the quota — rotating again
rotation done in 12.6s via rotate-keys#2: 2a09:bac5:b042:3705 -> 2a09:bac5:b043:1d37 (verified with a real request)
```

Note the rejected first attempt: the recycled block was **refused because the
verification request hit the wall**, which is the whole point of verifying with
a real request instead of trusting the address change.

### The five new proxy tests

| Test | What it proves |
|---|---|
| `t40_proxy_mode_config` | `--proxy` resolves to `warp mode proxy` + port, no TUN, no firewall, kill-switch and pin off **with a recorded reason** |
| `t41_proxy_rotation_verified` | a rotation in proxy mode goes through `rotate-keys`, the fake wall is detected, the new block is verified, and the rotation is invisible to the user's internet |
| `t42_bridge_end_to_end` | a real HTTP request → `CONNECT` → SOCKS5 → origin server returns `bridge-works` (no mocks: a real http.server, a real SOCKS5 helper, the real bridge) |
| `t43_proxy_status_and_doctor` | `status --json` exposes `warp_mode: proxy` + ports; `doctor` prints the bridge, the egress family and the exact `HTTPS_PROXY=…` line opencode needs |
| `t44_proxy_installer` | `install.sh --proxy` records proxy mode and makes **zero** calls to `iptables` (counted via a fake `iptables` in `PATH`) |
| `t45_real_proxy_rotation` | live: a genuine `/64` rotation on a real WARP tunnel, verified by a request, measured at 13 s |

### Bugs this round found (and the test that now catches each)

| Symptom seen live | Cause | Guard |
|---|---|---|
| `warp tunnel: not connected`, `Unable — Another process is bound to the proxy port` | two `warp-svc` daemons (manual + systemd) on port 40000 | `install.sh` now trusts an existing registration and waits longer; runbook notes `pkill -x warp-svc` before `systemctl restart` |
| rotation "succeeded" while the block never changed | probes ran unproxied and compared the container's own IPv4 | `probe_egress` and the stdlib fallback use the proxy; `rotate()` ensures the bridge first (`t41`) |
| two supervisors, two bridges after re-install | `pkill -f "ouc.py supervise"` never matched `start --portable` | fixed pattern + `/run` lock (`t13`, `t20`) |
| `rotation already in progress` on a manual `hop` | supervisor was mid-rotation and the CLI raced it | reported honestly, retried by `t45` |
| install reported a dead tunnel although it reconnected 3 s later | registration deleted before the reconnect could finish | `registration show` checked first |

### Not re-run in this session

`t30`–`t34` are the tunnel-mode live tests (they require a TUN device and
iptables); they passed 5/5 on a TUN-capable host and are unchanged in this
release. The offline suite covers every code path they touch, and `t45` covers
the live proxy path.

---

# TEST_RESULTS.md — opencode-unlimited 2.0.1 (history)

Everything below was **executed on a real machine**, not reviewed on paper.

| Item | Value |
|---|---|
| Date of the run | 2026-11-08 |
| Host | Debian GNU/Linux 13 (trixie), kernel with `/dev/net/tun`, IPv6 enabled |
| Python | 3.13.16 (stdlib only, no third-party packages) |
| Cloudflare WARP | `warp-cli` 2026.8.2115.0, `warp-svc` active, mode `warp` |
| Runner | `sudo bash tests/run_tests.sh` |
| Result | **28 passed, 0 failed, 0 skipped** in 284 s |
| Raw evidence | `tests/logs/` — `runner.FINAL.log` (whole run) plus one file per test |

```
results: 28 passed  0 failed  0 skipped
```

Reproduce exactly:

```bash
cd opencode-unlimited-2.3.1
sudo bash tests/run_tests.sh                 # offline + real (needs WARP)
bash tests/run_tests.sh --offline            # 23 tests, no WARP, no network changes
bash tests/run_tests.sh --select=t31         # one test
TEST_TIMEOUT=600 bash tests/run_tests.sh     # slower machines
```

### Real end-to-end test with opencode itself — added in 2.0.1

The suite below uses fakes for the offline half and a real WARP tunnel for the
real half. This section is different: it is a **real opencode 1.19.5 client
hitting the real free-tier limit**, with the tool installed from the shipped
archive. Setup: Debian 13, `warp-cli` 2026.8.2115.0, model
`opencode/flint-40b-free`, driver `tests/real-limit-test.sh`.

**Timeline, taken from opencode's log and `supervisor.log` (not from
wall-clock guesses):**

| Time (UTC) | Event | Source |
|---|---|---|
| 12:30:53.721 | opencode logs `AI_APICallError: Free usage limit reached…` | `~/.local/share/opencode/log/opencode.log` |
| 12:30:55 | `quota wall detected` — **2 s later** | `supervisor.log` |
| 12:30:56 | `kill-switch lifted` (real IP visible from here) | `supervisor.log` |
| 12:31:01 | `waiting 9s for the old registration to clear` | `supervisor.log` |
| 12:31:10 | `registration new: ok (attempt 1, cycle 1)` | `supervisor.log` |
| 12:31:12 | `kill-switch re-installed` → `rotation done in 16.76s` | `supervisor.log` |
| — | `/64` changed `2a09:bac5:b043:1caa` → `2a09:bac5:b043:119` | `api64.ipify.org` |

**19 seconds from the wall line to a fresh, working block, with no human
involvement.** Detection was automatic, the cooldown was respected, the guard
was lifted and restored, and the new block was not one we had already used.

A second real wall, 4 minutes later, exercised the spent-block logic:

```
12:25:05 WARN  quota wall detected (Free usage limit reached)
12:25:24 WARN  Cloudflare handed back a /64 we already exhausted (2a09:bac1:76c0:dba8) — asking for another one
12:25:41 INFO  rotation done in 33.61s: 2a09:bac5:b043:1caa -> 2a09:bac1:7680:dba8
```

And the honest end state after ~20 rotations in one day, when Cloudflare has no
unspent `/64` left for the device:

```
12:41:16 WARN  Cloudflare handed back a /64 we already exhausted (2a09:bac1:7680:dba8) — asking for another one
12:41:33 WARN  Cloudflare handed back a /64 we already exhausted (2a09:bac1:7680:dba8) — keeping it; the free quota
               for that block is already spent, so you may still be rate-limited until Cloudflare's window resets
12:41:33 INFO  rotation done in 33.59s: 2a09:bac5:b045:1541 -> 2a09:bac1:7680:dba8
```

The tunnel stays up, the internet keeps working, and the tool says plainly that
it could not find fresh quota instead of reporting a success it did not achieve.

Full narrative, verdict and limitations: **`docs/reports/REAL-OPENCODE-TEST.md`**.

### The shipped archive was re-verified after extraction

The ZIP was unpacked into an empty directory and both suites were run from
there — nothing from the build tree, no leftover install:

```
/tmp/zipcheck/opencode-unlimited-2.0.1$ sudo bash tests/run_tests.sh --offline
  results: 22 passed  0 failed  0 skipped

/tmp/zipcheck/opencode-unlimited-2.0.1$ sudo bash tests/run_tests.sh --select=t3
  PASS t30_real_install      rotation 18s: 2a09:bac5:b045:3705 -> 2a09:bac1:76c0:dba8
  PASS t31_real_auto_rotation
  PASS t32_real_no_deadlock  internet back after 39s
  PASS t33_real_hop          2a09:bac1:7680:dba8 -> 2a09:bac5:b041:1541
  PASS t34_real_uninstall
  results: 5 passed  0 failed  0 skipped
```

The offline suite never touches the real network: `warp-cli`, `iptables`,
the egress probe and `opencode` are replaced by deterministic fakes in
`tests/helpers/`, each driven by a JSON state file so a test can make
`registration new` fail twice and then succeed, or make the tunnel stay dead.

---

## 1. Requirement-by-requirement verdict

### R1 — Detect `Free usage limit reached`; idempotent; cooldown; never blacklist an empty /64

| Test | What it actually did | Result | Evidence |
|---|---|---|---|
| t03 | Wrote the verbatim opencode 1.19 wall text into a fake log, ran `ouc scan-once` | PASS — detected, `pending_wall=true` | `logs/03.raw` |
| t05 | Same with the legacy `QuotaExceeded` wording | PASS — still detected | `logs/runner.t05.log` |
| t04 | Ran the scan over identical bytes twice; then truncated the log **to the same byte length** and re-scanned | PASS — second scan reports `no new bytes`; the rewritten log is re-read (offset reset via the `tail_sig` hash, not just file size) | `logs/runner.t04.log` |
| t06 | Forced a wall, then a second wall inside the cooldown; then let the cooldown expire | PASS — second rotation refused with `skipped: cooldown`, the pending wall survived and was served afterwards | `logs/06.raw` |
| t07 | Rotation where the old egress could not be probed (`""`) | PASS — `blacklist after a rotation with unknown old block: []` | `logs/07.raw` |

Detection is a byte-offset cursor, not a grep of the whole file: the state
keeps `log_id` (`dev:inode`), `offset` and `tail_sig` (SHA-256 of the 64 bytes
before the offset). Same bytes can never fire twice; a new, shrunk or
silently rewritten log is re-read from 0. On the first pass after a
(re)start the supervisor *baselines* at the current end of the log, so
yesterday's wall does not trigger a rotation on boot.

### R2 — Wait ≥ 8–10 s between `registration delete` and `registration new`; bounded retries; no broken end state; full rotation < 30 s

| Test | What it actually did | Result | Evidence |
|---|---|---|---|
| t08 | Fake `warp-cli` records the timestamps it is called with; asserts the gap | PASS — `rotation took 11.16s`, `warp-cli rejections caused by racing the delete: 0` | `logs/08.raw` |
| t09 | Fake fails `registration new` twice with the real API error, then succeeds | PASS — `failed registration attempts before success: 2`, backoff 3 s → 6 s, then success | `logs/09.raw` |
| t31 | **Real** Cloudflare: fabricated wall in the live opencode log, real rotation | PASS — `2a09:bac1:7680:dba8 -> 2a09:bac5:b043:1d37` in **20 s** | `logs/31.raw` |
| t33 | **Real** `ouc hop` from an unprivileged user | PASS — `2a09:bac1:76a0:dba8 -> 2a09:bac5:b042:3705`, exit 0, one attempt | `logs/33.raw` |

Order of a rotation, as seen in the real log `logs/31.raw`:

```
rotation start (quota-wall); current egress=2a09:bac5:b044:3705::57b:2f
kill-switch lifted (traffic goes out on the real interface)
waiting 9s for the old registration to clear
registration new: ok (attempt 1, cycle 1)
kill-switch re-installed
```

Cloudflare sometimes hands the **same** /64 straight back. That is not an
error the user can fix, so `rotate()` repeats the whole
delete → settle → register → connect cycle (bounded by
`OUC_SAME_BLOCK_RETRIES`, default 2) before it reports failure. Bounded
retries, `reg_backoff * 2**(n-1)` backoff, and every failure path closes with
a firewall decision (see R3), so there is no half-rotated end state.

### R3 — The kill-switch must never cut the internet

| Test | What it actually did | Result | Evidence |
|---|---|---|---|
| t10 | Made `registration new` fail permanently with the guard installed | PASS — the `OUC_LEAKGUARD` rules were removed, internet reachable, `recorded error: registration failed: Error: Failed to communicate with the WARP API` | `logs/10.raw` |
| t11 | Normal rotation | PASS — guard re-installed on success | `logs/11.raw` |
| t12 | `OUC_DISABLE_KILL_SWITCH=1` | PASS — no rules at all, rotation still works | `logs/12.raw` |
| t15 | Supervisor with the tunnel already dead | PASS — `tunnel back after 14s; guard restored after +2s (True)` | `logs/15.raw` |
| t32 | **Real** `warp-cli disconnect` + `registration delete` while the guard was armed | PASS — `internet back after 38s`, egress an IPv6 address, guard rules restored | `logs/32.raw` |
| t34 | **Real** uninstall | PASS — still online over IPv6, no rules left behind | `logs/34.raw` |

Design: the rules are **lifted first** in every code path that can end with
no tunnel (rotation start, repair, startup with a dead tunnel, `stop`,
process exit via `ExecStopPost`, uninstall). If the tunnel does not come
back, the supervisor stays lifted, sets `degraded=true` and logs a
`SECURITY` line saying the real IP is visible — it never leaves the machine
firewalled with no way out. `sudo ouc rescue` is the last-resort path and
works even with a corrupt state file.

### R4 — No advertising, no signatures, no output mangling, no `AGENTS.md`

| Test | What it actually did | Result | Evidence |
|---|---|---|---|
| t01 | Built the v1 ad string at runtime, scanned every shipped file for it, grepped for code that writes an agent-rules file, then ran the wrapper | PASS — `shipped files containing an ad signature: none`, `code that writes an agent-rules file: none` | `logs/runner.t01.log` |
| t02 | Ran the same prompt through the real binary and through the wrapper, compared SHA-256 | PASS — byte-identical, including a deliberately missing trailing newline and colour codes | `logs/runner.t02.log` |
| t21 | Uninstall on a box carrying v1 leftovers | PASS — `/etc/sudoers.d/opencode-unlimited`, the user unit, the keeper, `~/.opencode/AGENTS.md` all gone | `logs/21.raw` |

```
direct: 66616b652d6f70656e636f6465206172672d636f756e743d320a414e53493a201b5b313b33316d7265641b5b306d0a6e6f2d747261696c696e672d6e65776c696e652d6d61726b6572
lane  : 66616b652d6f70656e636f6465206172672d636f756e743d320a414e53493a201b5b313b33316d7265641b5b306d0a6e6f2d747261696c696e672d6e65776c696e652d6d61726b6572
```

The wrapper `opencode-warp` only ever `exec`s the real binary. Nothing is
prepended, appended, filtered or rewritten — byte equality is asserted, not
assumed. The single base64 token `RWxlY3Ryb25DdXJzZWQ=` in the tree is a
*deletion* marker: it is decoded at runtime to recognise and remove the file
the old version planted.

### R5 — Work with no systemd user session (systemd **or** portable)

| Test | What it actually did | Result | Evidence |
|---|---|---|---|
| t13 | `ouc start` / `status` / `stop` with no systemd at all | PASS — one supervisor, PID file honoured, `pid before/after second start: 30309 / 30309` | `logs/13.raw`, `logs/13.status` |
| t18 | Full install with `systemd --user` unusable | PASS — `confirmed: systemd --user is not usable here`, portable mode, supervisor alive | `logs/18.raw` |
| t19 | Root unit install | PASS — unit file valid, `ExecStopPost` removes the rules even on a crash | `logs/19.raw` |
| t30 | **Real** clean install on the live host | PASS — `mode: systemd`, `supervisor: running (pid 31453)`, `warp tunnel: Connected`, `egress: 2a09:bac5:b044:3705::57b:2f`, `kill-switch: installed` | `logs/30.raw`, `logs/30.status` |
| t22 | `ouc doctor` | PASS — coherent report; exit 1 only because the sandbox had no tunnel at that moment | `logs/22.raw` |

`ouc status` and `ouc hop` share one liveness helper, so a healthy systemd
install is never misreported as "portable / not running", and a user with no
root can still ask the root supervisor for a hop. Missing `/dev/net/tun` or
iptables is reported as a clear, actionable message instead of a traceback,
and the hop is offered manually.

### R6 — Sudoers restricted

The v1 drop-in `/etc/sudoers.d/opencode-unlimited` granted a blanket
`NOPASSWD` rule for a user-writable script. v2 installs **no** sudoers file
at all: privileged work happens in a root-owned systemd unit, and the
unprivileged user talks to it through a request/result file
(`~/.local/state/opencode-unlimited/hop.request`, or `/tmp/opencode-unlimited/`
when `~/.local` is not writable). Uninstall deletes the v1 drop-in — verified
in t21. `sudo ouc status` also runs with no sudoers entry because the tools
are world-executable and read-only state is `0644`.

### R2b — behaviour under real opencode traffic (observed, not simulated)

| What happened | Result |
|---|---|
| Wall written by opencode itself | detected in **2 s** |
| Rotation, start to fresh working `/64` | **19 s** (17 s + detection) |
| Rotation that had to reject a spent `/64` | 33.6 s (2 cycles) |
| Guard restored after each rotation | yes, +2 s after connect |
| `/64` actually changed | yes — verified against `api64.ipify.org` |
| After the pool ran dry | warning logged, tunnel kept up, internet fine |
| Rotations in one busy day | 20, all logged, 10 old `/64`s blacklisted |

### R7 — Real tests with logs

This file. 23 offline + 5 real tests, all executed, all logs kept — plus the
real opencode limit test described above, run separately on 2026-11-08.

### R8 — Package contents

`README.md`, `INSTALL.md`, `UNINSTALL.md`, `SECURITY.md`,
`TEST_RESULTS.md`, `CHANGELOG.md`, `install.sh`, `uninstall.sh`, `ouc.py`
(`doctor`, `hop`, `rescue`, supervisor), `opencode-warp`, `tests/`, and
`tests/logs/` with the real logs of this run.

---

## 2. Full test table

### Offline (deterministic fakes, safe to run anywhere — 23 tests)

| # | Test | Assertion proved | Log |
|---|---|---|---|
| 1 | `t01_no_advertising_in_tree` | no ad text, no signature, nothing writes an agent-rules file | `runner.t01.log` |
| 2 | `t02_lane_is_transparent` | wrapper output is byte-identical to the real binary | `runner.t02.log` |
| 3 | `t03_detect_real_message` | `Free usage limit reached` is detected | `03.raw` |
| 4 | `t04_detection_is_idempotent` | same bytes fire once; a rewritten log is re-read | `runner.t04.log` |
| 5 | `t05_detects_legacy_message` | `QuotaExceeded` still detected | `runner.t05.log` |
| 6 | `t06_cooldown_and_pending` | cooldown blocks a second rotation; pending survives | `06.raw` |
| 7 | `t07_blacklist_never_empty` | an unknown/empty egress is never blacklisted | `07.raw` |
| 8 | `t08_rotation_respects_settle` | ≥ 8 s settle, whole rotation < 30 s | `08.raw` |
| 9 | `t09_retry_with_backoff` | 2 failed registrations retried with backoff, then success | `09.raw` |
| 10 | `t10_failure_keeps_internet` | a failed rotation leaves no firewall and no deadlock | `10.raw` |
| 11 | `t11_firewall_restored_on_success` | guard re-installed after a good rotation | `11.raw` |
| 12 | `t12_disable_killswitch_env` | `OUC_DISABLE_KILL_SWITCH=1` really disables it | `12.raw` |
| 13 | `t13_portable_lifecycle` | start/status/stop, single instance, PID file stable | `13.raw` |
| 14 | `t14_supervisor_does_the_rotation` | wall at the end of the pipeline → supervisor rotates by itself | `14.raw` |
| 15 | `t15_supervisor_repairs_dead_tunnel` | dead tunnel repaired in 14 s, guard re-armed 2 s later, no deadlock | `15.raw` |
| 16 | `t16_log_rotation` | logs rotate instead of growing forever | `16.raw` |
| 17 | `t17_state_corruption_recovery` | `state.json` full of garbage → recovered, still valid JSON | `runner.t17.log` |
| 18 | `t18_install_portable` | install with no systemd user session | `18.raw` |
| 19 | `t19_install_systemd_unit` | root unit written correctly | `19.raw` |
| 20 | `t20_install_idempotent` | second install keeps the same supervisor PID (`31055 / 31055`) | `20.raw` |
| 21 | `t21_uninstall_complete` | everything removed, including v1 leftovers | `21.raw` |
| 22 | `t22_doctor` | coherent health report | `22.raw` |
| 23 | `t23_blacklist_skips_spent_block` | a `/64` already burned today is rejected and another one requested | `23.raw` |

### Real (this machine, live Cloudflare WARP — 5 tests)

| # | Test | Measured | Log |
|---|---|---|---|
| 30 | `t30_real_install` | clean install → supervisor running, tunnel connected, guard armed | `30.raw`, `30.status` |
| 31 | `t31_real_auto_rotation` | wall detected → `2a09:bac1:7680:dba8` → `2a09:bac5:b043:1d37` in **20 s** | `31.raw` |
| 32 | `t32_real_no_deadlock` | tunnel destroyed under an armed guard → internet back in **38 s** | `32.raw` |
| 33 | `t33_real_hop` | unprivileged `ouc hop` → `2a09:bac1:76a0:dba8` → `2a09:bac5:b042:3705` | `33.raw` |
| 34 | `t34_real_uninstall` | uninstall → still online over IPv6, no rules left | `34.raw` |

---

## 3. Bugs found by these tests (and fixed)

These were all caught by running the suite, not by reading it:

1. **Guard deadlock** — the rotation deleted the registration while the
   firewall blocked the WARP control API, so it could never come back. Fixed
   by lifting the rules before any teardown.
2. **`StateLock` self-deadlock** — a nested `with` on the same lock blocked
   forever; the registry is now depth-counted.
3. **Pending wall lost during cooldown** — detection inside the cooldown
   window was never served after it expired. `scan-once` now always consults
   the pending state.
4. **`grep -c … || echo 0`** in the runner produced `0\n0` and broke a
   counter assertion.
5. **Corrupt state file** was fatal instead of recoverable.
6. **Truncate-to-same-length** defeated the offset check → added `tail_sig`.
7. **Ad literal hidden in `install.sh`** (a `grep` for a v1 marker) tripped
   the ad scan → replaced with a runtime-decoded marker.
8. **Leaked supervisors** between tests inflated the process count → the
   runner now `pkill`s its own leftovers and asserts the PID file.
9. **`mode` was never written to `config.json`** by `install.sh`, so a
   perfectly healthy systemd install reported `mode: portable`,
   `alive: false`, and `ouc hop` refused to run. Fixed by recording the mode
   at install time and by auto-detecting it from the installed unit;
   `status`, `hop` and `doctor` now share one liveness helper
   (`systemd unit active` **or** a live PID file).
10. **Startup rotated on a historic wall** — the first scan read the log from
    byte 0 and found yesterday's quota message, so a fresh install
    disconnected the tunnel during its own verification. The first scan now
    baselines at the current end of the log.
11. **Cloudflare returns the same /64** after a fresh registration → bounded
    retry of the whole cycle instead of a hard failure.
12. **`ouc hop` as a normal user** failed when `~/.local` was root-owned →
    added a fallback request channel under `/tmp/opencode-unlimited/`.
13. **`ouc status` lied to normal users** (found live): without root, the
    `iptables -C` query fails, so a healthy, armed kill-switch was reported as
    "NOT installed". The supervisor now records `guard_installed` in
    `state.json`; an unprivileged `status` reports that and says so, while
    `sudo ouc status` still asks the kernel.
14. **The blacklist silently dropped its own entries** (found live): blocks were
    stored as bare `/64` strings but re-validated through `norm64()`, which
    expected a full address — so every entry except the newest was discarded on
    each rotation. `norm64()` now accepts both forms.
15. **The blacklist was never consulted** (found live): rotation accepted any
    block that merely differed from the current one, including blocks already
    exhausted that day, so a "successful" rotation could leave you limited one
    request later. Spent blocks (24 h TTL) are now rejected and retried, with an
    honest warning when nothing fresh is available. New test `t23`.

---

## 4. Honest limitations

- **Cloudflare recycles `/64`s.** The free quota is per block per window, so on
  a heavy day it hands back blocks whose quota is already spent. The tool now
  rejects the ones it remembers (`t23`) and warns when it runs out of better
  options — but no tool can conjure quota that Cloudflare is not giving out.
- **opencode itself retries before it gives up.** In this run a limited
  `opencode run` took 88–300 s to return even though the wall was logged within
  2 s. The in-flight request still fails; the *next* one goes out on the new
  block. That delay is opencode's, not ours.
- The real tests need a machine where WARP can actually connect (IPv6
  egress). In a container without `/dev/net/tun` they report `SKIP`, which is
  why the runner keeps the offline suite separate and dependency-free.
- Cloudflare's per-/64 quota (~48–80 requests per window) is measured
  behaviour, not a documented contract. Detection never depends on that
  number: it only reacts to the wall line.
- `t22` exits 1 when no tunnel exists; the test treats that as a correct
  report, not a failure.
- While a rotation is in progress the real IP is visible — that is
  unavoidable if the machine is to keep its internet. It is logged as a
  `SECURITY` line and documented in `SECURITY.md`.

---

# 2.1.0 — what the real measurements changed

Same machine, same day, same live WARP tunnel and the same opencode 1.19.5.
The numbers below are from `tests/logs/31.raw`, `32.raw`, `33.raw` and
`/var/lib/opencode-unlimited/supervisor.log`.

## Result

```
28 passed, 0 failed, 0 skipped     (offline suite, now including t24–t28)
 5 passed, 0 failed, 0 skipped     (live WARP: t30–t34)
```

## Finding 1 — rotating /64s was doing nothing for IPv4 traffic

`ss -tnp` during an ordinary request showed opencode dialling
`172.16.0.2 → 104.20.32.17:443` and **only** that; the tunnel's IPv6 address
was never used. WARP's IPv4 egress is a shared pool of five addresses, so a new
`/64` changed the address the backend saw not at all.

After installing the pin (managed block in `/etc/hosts` for `opencode.ai` and
`api.opencode.ai`):

```
before:  1 × 172.16.0.2 → 104.20.32.17:443   + an IPv6 socket   (probe: LIMITED)
after :  1 × [2606:4700:10::6814:2011]:443      only            (probe: OK)
```

A pin with no IPv6 path behind it breaks the site outright (`curl: (7)`) — which
is why installation is conditional on a resolved AAAA record and the supervisor
removes the pin whenever the tunnel drops.

## Finding 2 — rotate-keys is 5× faster than re-registration

| Path | Wall → usable, measured |
|---|---|
| `warp-cli tunnel rotate-keys` + real verification | **7.0 s** (auto), **7.06 s** (manual hop, first attempt), 7.84 s, 8.21 s, 9.66 s |
| `registration delete` + `new` (v2.0.1 behaviour) | 17–25 s |

## Finding 3 — a rate-limited block hangs, it does not error

Verification used to be a blocking `opencode run` with a 25 s timeout. On a
burned block opencode streams nothing and never exits; two attempts cost **53 s**
and still produced no answer. Verification now polls the opencode log while the
request runs and kills it the moment a quota line appears, and (when the
supervisor is root) runs the request as the target user, because `opencode run`
with root's `$HOME` hangs indefinitely.

## Finding 4 — recycled blocks are the normal case

`2a09:bac1:7680:dba8` — burned during the first proof-of-concept run — was
handed back later the same afternoon, still limited. An address change proves
nothing; only a request does. Blocks therefore carry timestamps in
`state.json`, expire after **4 h** (measured window: a block burned at 12:05 was
usable again at 16:15, one burned at 15:53 was still limited at 16:10), and are
skipped while they are hot.

## What the rotation does now

1. install/refresh the IPv6 pin
2. lift the kill-switch (the repair window stays open, as documented)
3. `warp-cli tunnel rotate-keys` → wait for a new IPv6 egress
4. skip it if it is the same block or a recently spent one
5. **make one real request** (`ouc verify` logic); a wall or a hang means
   "try again" (up to `OUC_KEYS_ATTEMPTS`)
6. if no candidate can be confirmed: full re-registration (delete → settle →
   new), same verification
7. if that fails too: stay online, record the error, tell the user to run
   `ouc hop` — never a dead end
