# UNINSTALL.md — opencode-unlimited 2.7.2

Removal is designed to be complete **and** to leave your network working.
The automated test `t21_uninstall_complete` checks every path below, and
`t34_real_uninstall` checks that the machine is still online over IPv6
afterwards (`egress=2a09:bac1:76e0:dba8::2e9:1f`, zero firewall rules left).
`t98_installer_psiphon_lifecycle` checks the Psiphon engine lifecycle
(binary placed, state dirs owned, doctor ready, clean removal).

---

## 1. Normal removal

```bash
cd opencode-unlimited-2.7.2
sudo bash uninstall.sh          # or: sudo bash install.sh --uninstall
```

Expected output:

```
  removing opencode-unlimited ...
  stopping supervisor...
  stopping proxy bridge...
  stopping psiphon fallback tunnel...
    removed /usr/local/bin/psiphon-tunnel-core
  stopping riseup fallback tunnel...
  removing systemd units...
    removed /etc/systemd/system/opencode-unlimited.service
  removing firewall...
  removing legacy sudoers entry...
  removing legacy advertising file...
  restoring the opencode entry point...
  removing legacy + current files...
    removed /usr/local/lib/opencode-unlimited
    removed /usr/local/bin/ouc
    removed /var/lib/opencode-unlimited
  uninstalled. opencode itself and your sessions are untouched.
  (the cloudflare-warp package is left installed on purpose)
  checking that the network is not firewalled...
  ✓ no leak-guard rules left

  ✓ uninstalled. opencode itself, your sessions and cloudflare-warp are untouched.
```

Right afterwards, on the test machine: `curl -s -6 https://api64.ipify.org` →
`2a09:bac5:b045:3705::57b:25`, `iptables -S OUTPUT` → no `OUC` rules. Internet
intact, nothing left behind.

What that does, in order:

1. Stops the service (`systemctl disable --now`) or the portable supervisor
   (SIGTERM to the PID in `/var/lib/opencode-unlimited/supervisor.pid`,
   wait, then SIGKILL if it ignores the first signal).
2. Stops the proxy bridge and the Psiphon fallback tunnel (both outlive the
   supervisor in their own sessions), and removes the `psiphon-tunnel-core`
   binary **if the installer placed it** — a binary you installed yourself is
   left in place. It also stops the bundled Riseup userspace proxy and removes
   its binaries with the library directory; an operator-supplied
   `OUC_RISEUP_PROXY_BIN` outside that tree is left alone.
3. Removes every firewall rule the tool created — `OUC_LEAKGUARD` in both
   `iptables` and `ip6tables` — *before* anything else, so a half-finished
   uninstall can never firewall you in.
4. Deletes its own files and state (including
   `/var/lib/opencode-unlimited/psiphon/`).
5. Re-checks the firewall and removes any rule that survived.
6. Prints exactly what it did not touch.

## 2. If `ouc` is already gone

`uninstall.sh` falls back to running the bundled `ouc.py` directly, and if
that is gone too it performs the whole cleanup with plain shell commands
(unit, firewall, files). Nothing needs to be installed for the uninstaller
to work.

## 3. What is removed

| Path | Note |
|---|---|
| `/etc/systemd/system/opencode-unlimited.service` | the root unit |
| `/usr/local/lib/opencode-unlimited/` | the program |
| `/usr/local/bin/ouc`, `/usr/local/bin/opencode-warp` | entry points |
| `/usr/local/bin/psiphon-tunnel-core` | the fallback engine — **only if the installer placed it** (see §4) |
| `/var/lib/opencode-unlimited/` | state, logs, pidfile, locks, and the `psiphon/` subdir (config, datastore, pidfile) |
| `~/.local/state/opencode-unlimited/` | the hop request channel |
| `/tmp/opencode-unlimited/` | fallback hop channel |
| `~/.local/bin/opencode` | **only** if the installer replaced it; the backup `opencode.pre-ouc` is restored |

### Leftovers from the original v1 version (also removed)

| Path | Why it must go |
|---|---|
| `/etc/sudoers.d/opencode-unlimited` | blanket `NOPASSWD` rule for a user-writable script |
| `~/.config/systemd/user/opencode-unlimited-guard.service` | user-session unit |
| `/usr/local/bin/opencode-unlimited-keeper` | self-restoring watchdog |
| `~/.local/bin/opencode-warp` | v1 launcher |
| `~/.local/share/opencode-unlimited/` | v1 state |
| `~/.opencode/AGENTS.md` | the planted advertising file |
| `/etc/systemd/system/opencode-unlimited-keeper.service` | v1 keeper unit |

The ad file is recognised by a marker that is stored base64-encoded and
decoded only at runtime, so the repository itself contains no advertising
text. Removal is by deletion only — there is no self-restoring mechanism
anywhere in this version, so the file stays gone.

## 4. What is deliberately *not* removed

- **Cloudflare WARP and your WARP registration.** You may use it for other
  things. To remove that too:

  ```bash
  sudo warp-cli --accept-tos disconnect
  sudo warp-cli --accept-tos registration delete
  sudo apt-get remove cloudflare-warp      # optional
  ```

  If you later reinstall this tool, the installer registers a new device
  automatically.

- **A `psiphon-tunnel-core` binary you installed yourself.** The uninstaller
  only removes the binary when the installer placed it (recorded as
  `psiphon_installed_by_ouc` in the config). If you supplied the binary via
  `OUC_PSIPHON_BIN_SRC` or placed it at `/usr/local/bin/psiphon-tunnel-core`
  by hand, it is left in place — remove it yourself if you want it gone:

  ```bash
  sudo rm -f /usr/local/bin/psiphon-tunnel-core
  ```

- **opencode itself**, your sessions, your logs, your shell configuration.
  Nothing in your shell profile is ever edited by this tool.

## 5. Verify the removal

```bash
command -v ouc || echo "ouc gone"
command -v psiphon-tunnel-core || echo "psiphon gone (if the installer placed it)"
pgrep -f psiphon-tunnel-core || echo "no psiphon process"
systemctl status opencode-unlimited.service    # should be "could not be found"
sudo iptables -S OUTPUT | grep OUC || echo "no v4 rules"
sudo ip6tables -S OUTPUT | grep OUC || echo "no v6 rules"
ls /var/lib/opencode-unlimited 2>/dev/null || echo "state gone"
curl -s -6 https://api64.ipify.org || echo "IPv6 egress gone (WARP removed)"
```

## 6. Emergency: something is blocking my traffic

If you suspect a firewall rule survived, or the machine has no internet:

```bash
sudo ouc rescue          # if ouc still exists
```

or, if it does not:

```bash
sudo iptables  -D OUTPUT -j OUC_LEAKGUARD 2>/dev/null
sudo iptables  -F OUC_LEAKGUARD 2>/dev/null
sudo iptables  -X OUC_LEAKGUARD 2>/dev/null
sudo ip6tables -D OUTPUT -j OUC_LEAKGUARD 2>/dev/null
sudo ip6tables -F OUC_LEAKGUARD 2>/dev/null
sudo ip6tables -X OUC_LEAKGUARD 2>/dev/null
```

Those six commands remove the entire leak guard. They are the same ones
`ouc rescue` runs, and they are safe to run at any time.
