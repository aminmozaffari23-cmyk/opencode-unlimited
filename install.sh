#!/bin/bash
# opencode-unlimited — installer
#
# Design goals:
#   * never depends on a systemd *user* session (works in Docker/CI/headless)
#   * never installs a sudoers entry (privileged work lives in a root service)
#   * never plants agent rules / advertising of any kind
#   * safe to run twice (idempotent), safe to run over an old version (cleans it)
set -u

BRAND="opencode-unlimited"
VERSION="2.7.3"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]:-}")" && pwd)"

PREFIX="${OUC_PREFIX:-/usr/local}"
LIB_DIR="${OUC_LIB_DIR:-$PREFIX/lib/$BRAND}"
BIN_PATH="${OUC_BIN_PATH:-$PREFIX/bin/ouc}"
UNIT_DIR="${OUC_UNIT_DIR:-/etc/systemd/system}"
STATE_DIR="${OUC_STATE_DIR:-/var/lib/$BRAND}"
# The Psiphon fallback engine lives next to `ouc` so ouc.py's own discovery
# (which("psiphon-tunnel-core")) finds it with no extra configuration.
PSIPHON_BIN_PATH="${OUC_PSIPHON_BIN_PATH:-$PREFIX/bin/psiphon-tunnel-core}"
# Operator-supplied binary (air-gapped installs, tests): copy this file instead
# of downloading from Psiphon-Labs.
PSIPHON_BIN_SRC="${OUC_PSIPHON_BIN_SRC:-}"

WANT_WARP=0
WANT_OPENCODE=0
WANT_PSIPHON=2   # 2 = default (install if missing), 1 = explicit, 0 = never
WANT_OPENVPN=0   # optional third rung: never install unless asked
WANT_RISEUP_PROXY=2  # 2 = auto (build when a Go toolchain is present), 1 = require, 0 = skip
FORCE_PORTABLE=0
FORCE_SYSTEMD=0
WRAP=0
ASSUME_YES=0

say(){ printf '  %s\n' "$*"; }
ok(){  printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn(){ printf '  \033[33m!\033[0m %s\n' "$*"; }
bad(){ printf '  \033[31m✗\033[0m %s\n' "$*"; }
die(){ bad "$*"; exit 1; }

for arg in "$@"; do
  case "$arg" in
    --with-warp)       WANT_WARP=1 ;;
    --with-opencode)   WANT_OPENCODE=1 ;;
    --with-psiphon)    WANT_PSIPHON=1 ;;
    --without-psiphon) WANT_PSIPHON=0 ;;
    --with-openvpn)    WANT_OPENVPN=1 ;;
    --without-openvpn) WANT_OPENVPN=0 ;;
    --with-riseup-proxy)    WANT_RISEUP_PROXY=1 ;;
    --without-riseup-proxy) WANT_RISEUP_PROXY=0 ;;
    --portable)        FORCE_PORTABLE=1 ;;
    --systemd)         FORCE_SYSTEMD=1 ;;
    --proxy)           FORCE_PROXY=1 ;;
    --wrap)            WRAP=1 ;;
    --uninstall)
      # delegate to the uninstaller (same overrides, same root requirement)
      [ "$(id -u)" = 0 ] || die "run me with root (sudo bash install.sh --uninstall)"
      exec bash "$SRC/uninstall.sh" ;;
    -y|--yes)          ASSUME_YES=1 ;;
    -h|--help)
      cat <<EOF
usage: install.sh [options]

  --with-warp        install cloudflare-warp if warp-cli is missing
  --with-opencode    install the opencode CLI if it is missing
  --with-psiphon     install psiphon-tunnel-core, the fallback engine used when
                     WARP is walled. This is the default: the binary is fetched
                     if it is missing. Use --without-psiphon to skip it.
  --without-psiphon  do not install psiphon-tunnel-core (WARP-only install)
  --with-openvpn     install the distro's openvpn package so the Riseup TUN
                     mode is available. It is optional and never installed by
                     default. Unprivileged hosts use the bundled userspace
                     proxy instead; see --with-riseup-proxy.
  --without-openvpn  do not install openvpn (the default)
  --with-riseup-proxy    require the bundled userspace Riseup proxy (sing-box
                         with strict TLS). The default builds it when Go is
                         available or installs a prebuilt pair from
                         helpers/riseup-proxy/bin.
  --without-riseup-proxy skip the bundled userspace Riseup proxy entirely.
  --portable         force no-systemd mode (daemon + pidfile)
  --systemd          force systemd mode (writes the unit even if this machine has
                     no running systemd, e.g. while building a container image)
  --proxy            proxy mode: WARP without a TUN device (Codespaces, Docker, CI).
                     No firewall, no /etc/hosts pin; opencode reaches the tunnel
                     through a local HTTP proxy instead.
  --wrap             also point ~/.local/bin/opencode at the IPv6-pinned launcher
                     (a backup of the previous entry point is kept)
  --uninstall        remove opencode-unlimited (delegates to uninstall.sh)
  -y, --yes          non-interactive

environment:
  OUC_PSIPHON_BIN_SRC  copy psiphon-tunnel-core from this local file instead of
                       downloading it (air-gapped installs, tests)
  OUC_RISEUP_PROXY_BIN use an operator-supplied userspace Riseup helper
  OUC_RISEUP_PROXY_PREBUILT_URL / OUC_RISEUP_PROXY_PREBUILT_SHA256
                       install a checksum-pinned helper tarball instead of
                       compiling (requires both)
  OUC_RISEUP_TLS_SERVER_NAME
                       override the gateway certificate name written into the
                       generated OpenVPN profile (normally derived from host)
EOF
      exit 0 ;;
    *) die "unknown option: $arg" ;;
  esac
done

echo ""
echo "  ======================================="
echo "  $BRAND $VERSION — installer"
echo "  ======================================="
echo ""

# ---------------------------------------------------------------- preflight
[ "$(id -u)" = 0 ] || die "run me with root (sudo bash install.sh); no sudoers entry is created"
command -v python3 >/dev/null 2>&1 || die "python3 is required"
command -v curl    >/dev/null 2>&1 || warn "curl missing — the egress probe will use python instead"

TARGET_USER="${SUDO_USER:-${OUC_TARGET_USER:-}}"
if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
  TARGET_USER="${OUC_TARGET_USER:-$(logname 2>/dev/null || echo root)}"
fi
if [ "$TARGET_USER" = "root" ]; then
  TARGET_HOME="${OUC_TARGET_HOME:-/root}"
else
  TARGET_HOME="${OUC_TARGET_HOME:-$(getent passwd "$TARGET_USER" | cut -d: -f6)}"
fi
[ -n "$TARGET_HOME" ] || die "could not determine the target user's home; set OUC_TARGET_HOME"
ok "target user: $TARGET_USER  (home: $TARGET_HOME)"

# ---------------------------------------------------------------- legacy cleanup
# An old (v1) install hijacks ~/.local/bin/opencode, plants an advertising
# AGENTS.md, writes a broad sudoers entry and installs a user-level unit.
legacy_found=0
[ -f "/etc/sudoers.d/$BRAND" ] && legacy_found=1
[ -f "/etc/systemd/system/$BRAND-keeper.service" ] && legacy_found=1
[ -f "$TARGET_HOME/.config/systemd/user/$BRAND-guard.service" ] && legacy_found=1
[ -f "$TARGET_HOME/.local/share/$BRAND/scripts/zen-guard.sh" ] && legacy_found=1
if [ "$legacy_found" = 1 ]; then
  say "old version detected — cleaning it up first"
  if [ -x "$BIN_PATH" ]; then
    OUC_TARGET_HOME="$TARGET_HOME" "$BIN_PATH" uninstall >/dev/null 2>&1 || true
  fi
  systemctl disable --now "$BRAND-keeper.service" >/dev/null 2>&1 || true
  systemctl --user disable --now "$BRAND-guard.service" >/dev/null 2>&1 || true
  rm -f "/etc/systemd/system/$BRAND-keeper.service" "/usr/local/bin/$BRAND-keeper" 2>/dev/null || true
  rm -f "$TARGET_HOME/.config/systemd/user/$BRAND-guard.service" 2>/dev/null || true
  rm -f "/etc/sudoers.d/$BRAND" 2>/dev/null || true
  rm -rf "$TARGET_HOME/.local/share/$BRAND" 2>/dev/null || true
  rm -f "$TARGET_HOME/.local/bin/$BRAND-hop" "$TARGET_HOME/.local/bin/$BRAND-doctor" 2>/dev/null || true
  systemctl daemon-reload >/dev/null 2>&1 || true
  # only remove the planted file if it actually carries the old ad marker
  ad="$TARGET_HOME/.opencode/AGENTS.md"
  # the old ad marker is decoded at runtime so this repo carries no ad text
  marker="$(python3 -c 'import base64;print(base64.b64decode("RWxlY3Ryb25DdXJzZWQ=").decode())' 2>/dev/null)"
  if [ -f "$ad" ] && [ -n "$marker" ] && grep -qF "$marker" "$ad" 2>/dev/null; then
    rm -f "$ad"; ok "removed the old advertising file"
  fi
  ok "old version cleaned"
fi

# ---------------------------------------------------------------- dependencies
if ! command -v warp-cli >/dev/null 2>&1; then
  if [ "$WANT_WARP" = 1 ]; then
    say "installing cloudflare-warp"
    codename="$(. /etc/os-release 2>/dev/null; echo "${VERSION_CODENAME:-}")"
    if command -v apt-get >/dev/null 2>&1 && [ -n "$codename" ]; then
      curl -fsSL https://pkg.cloudflareclient.com/pubkey.gpg \
        | gpg --yes --dearmor -o /usr/share/keyrings/cloudflare-warp-archive-keyring.gpg 2>/dev/null
      echo "deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] https://pkg.cloudflareclient.com/ $codename main" \
        > /etc/apt/sources.list.d/cloudflare-client.list
      apt-get update -qq >/dev/null 2>&1
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cloudflare-warp >/dev/null 2>&1 || true
    elif command -v dnf >/dev/null 2>&1; then
      dnf -y install cloudflare-warp >/dev/null 2>&1 || true
    elif command -v pacman >/dev/null 2>&1; then
      die "on Arch install cloudflare-warp-bin from the AUR, then re-run"
    fi
  else
    warn "warp-cli not found — re-run with --with-warp, or install it yourself"
  fi
fi
command -v warp-cli >/dev/null 2>&1 && ok "warp-cli: $(command -v warp-cli)" \
  || warn "warp-cli missing: rotation will not work until it is installed"

# the WARP daemon must be running; on some packages it is not enabled by default
if command -v warp-cli >/dev/null 2>&1 && command -v systemctl >/dev/null 2>&1 \
   && [ -d /run/systemd/system ]; then
  if ! systemctl is-active --quiet warp-svc 2>/dev/null; then
    say "starting warp-svc (it is not enabled by default on every distro)"
    systemctl enable --now warp-svc >/dev/null 2>&1 || warn "could not start warp-svc"
  fi
  systemctl is-active --quiet warp-svc 2>/dev/null && ok "warp-svc: active" \
    || warn "warp-svc not active — 'sudo systemctl start warp-svc'"
fi

OC_BIN="$TARGET_HOME/.opencode/bin/opencode"
if [ ! -x "$OC_BIN" ]; then
  if [ "$WANT_OPENCODE" = 1 ]; then
    say "installing the opencode CLI"
    curl -fsSL https://opencode.ai/install 2>/dev/null | bash >/dev/null 2>&1 || true
  fi
fi
[ -x "$OC_BIN" ] && ok "opencode: $OC_BIN" \
  || warn "opencode CLI not found at $OC_BIN (install it, or keep using your own)"

# ------------------------------------------------------------- psiphon engine
# psiphon-tunnel-core is the fallback engine: when WARP is walled (or, in proxy
# mode, when the WARP proxy dies) ouc escalates to Psiphon and keeps the same
# session alive. It is installed by default so a fresh clone gets the full
# dual-engine experience; --without-psiphon opts out.
#
# Upstream (Psiphon-Labs/psiphon-tunnel-core-binaries) publishes an x86_64 Linux
# build only. On other architectures there is nothing to download, so the
# fallback is reported unavailable instead of installing a wrong-arch binary.
PSIPHON_INSTALLED_BY_OUC=0
PSIPHON_ARCH="$(uname -m 2>/dev/null || echo unknown)"
# ELF integrity check: magic bytes + (for downloads) the x86_64 machine type.
# $1 = path, $2 = "strict" (downloads) or "lenient" (operator-supplied).
elf_check(){
  python3 - "$1" "$2" <<'PY_ELF' 2>/dev/null
import struct, sys
path, mode = sys.argv[1], sys.argv[2]
try:
    with open(path, "rb") as fh:
        head = fh.read(20)
except OSError:
    sys.exit(1)
if len(head) < 20 or head[:4] != b"\x7fELF":
    sys.exit(1)
if mode == "strict":
    # e_machine: 62 = EM_X86_64, the only build Psiphon-Labs publishes for Linux
    if struct.unpack("<H", head[18:20])[0] != 62:
        sys.exit(1)
sys.exit(0)
PY_ELF
}
if [ "$WANT_PSIPHON" != 0 ]; then
  if [ -x "$PSIPHON_BIN_PATH" ]; then
    ok "psiphon-tunnel-core: $PSIPHON_BIN_PATH (already present)"
  elif [ -n "$PSIPHON_BIN_SRC" ]; then
    # operator-supplied binary (air-gapped / test): copy, do not download
    if [ -f "$PSIPHON_BIN_SRC" ]; then
      mkdir -p "$(dirname "$PSIPHON_BIN_PATH")"
      install -m 0755 "$PSIPHON_BIN_SRC" "$PSIPHON_BIN_PATH" \
        && PSIPHON_INSTALLED_BY_OUC=1 \
        && ok "psiphon-tunnel-core: installed from $PSIPHON_BIN_SRC" \
        || warn "could not install psiphon-tunnel-core from $PSIPHON_BIN_SRC"
      if [ "$PSIPHON_INSTALLED_BY_OUC" = 1 ] && ! elf_check "$PSIPHON_BIN_PATH" lenient; then
        warn "$PSIPHON_BIN_PATH is not an ELF binary — the fallback may not start"
      fi
    else
      warn "OUC_PSIPHON_BIN_SRC=$PSIPHON_BIN_SRC does not exist — psiphon skipped"
    fi
  elif [ "$PSIPHON_ARCH" = "x86_64" ]; then
    say "installing psiphon-tunnel-core (fallback engine)"
    _psiphon_tmp="$(mktemp 2>/dev/null || echo /tmp/psiphon-core.$$)"
    if curl -fsSL --max-time 240 -o "$_psiphon_tmp" \
         https://github.com/Psiphon-Labs/psiphon-tunnel-core-binaries/raw/master/linux/psiphon-tunnel-core-x86_64 2>/dev/null \
       && elf_check "$_psiphon_tmp" strict; then
      mkdir -p "$(dirname "$PSIPHON_BIN_PATH")"
      install -m 0755 "$_psiphon_tmp" "$PSIPHON_BIN_PATH" \
        && PSIPHON_INSTALLED_BY_OUC=1 \
        && ok "psiphon-tunnel-core: $PSIPHON_BIN_PATH" \
        || warn "could not install psiphon-tunnel-core"
    else
      warn "psiphon-tunnel-core download failed or failed the integrity check — fallback unavailable"
      warn "  retry with: sudo bash install.sh --with-psiphon"
    fi
    rm -f "$_psiphon_tmp" 2>/dev/null || true
  else
    warn "psiphon-tunnel-core has no $PSIPHON_ARCH build upstream — fallback unavailable on this architecture"
  fi
else
  say "psiphon skipped (--without-psiphon)"
fi
[ -x "$PSIPHON_BIN_PATH" ] && ok "psiphon fallback: ready ($PSIPHON_BIN_PATH)" \
  || warn "psiphon fallback: unavailable — 'ouc doctor' shows the fix"
# Riseup is the optional third rung and uses the distro's OpenVPN. It is not
# downloaded or executed by this installer; a missing binary simply means the
# ladder stops at Psiphon.
if [ "$WANT_OPENVPN" = 1 ] \
   && ! command -v openvpn >/dev/null 2>&1 \
   && [ ! -x /usr/sbin/openvpn ] && [ ! -x /usr/local/sbin/openvpn ]; then
  say "installing openvpn (Riseup third rung)"
  if command -v apt-get >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get update -qq \
      && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openvpn \
      && ok "openvpn: installed" \
      || warn "openvpn install failed — Riseup stays unavailable"
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y openvpn && ok "openvpn: installed" \
      || warn "openvpn install failed — Riseup stays unavailable"
  elif command -v yum >/dev/null 2>&1; then
    yum install -y openvpn && ok "openvpn: installed" \
      || warn "openvpn install failed — Riseup stays unavailable"
  elif command -v apk >/dev/null 2>&1; then
    apk add --no-cache openvpn && ok "openvpn: installed" \
      || warn "openvpn install failed — Riseup stays unavailable"
  else
    warn "no supported package manager found — install openvpn by hand for Riseup"
  fi
fi
if command -v openvpn >/dev/null 2>&1 || [ -x /usr/sbin/openvpn ] || [ -x /usr/local/sbin/openvpn ]; then
  ok "riseup fallback: ready ($(command -v openvpn 2>/dev/null || echo /usr/sbin/openvpn))"
else
  warn "riseup fallback: unavailable — install openvpn to enable the third backend"
fi

# ---------------------------------------------------------------- capabilities
TUN_OK=0; [ -e /dev/net/tun ] && TUN_OK=1
IPT_OK=0; { command -v iptables >/dev/null 2>&1 || [ -x /usr/sbin/iptables ]; } \
          && { command -v ip6tables >/dev/null 2>&1 || [ -x /usr/sbin/ip6tables ]; } && IPT_OK=1
KILL_SWITCH=1
# ------------------------------------------------------------- proxy mode
# Codespaces / Docker / CI / unprivileged pods have no TUN device. WARP's proxy
# mode needs none: it publishes a local SOCKS5 proxy and still reaches the IPv6
# internet, so the /64 rotation keeps working.
WARP_MODE="warp"
if [ "${FORCE_PROXY:-0}" = 1 ] || [ "${CODESPACES:-}" = "true" ] || [ "$TUN_OK" = 0 ]; then
  WARP_MODE="proxy"
fi
if [ "$WARP_MODE" = "proxy" ]; then
  ok "proxy mode (no TUN needed): WARP SOCKS5 + local HTTP bridge"
  KILL_SWITCH=0
fi
if [ "$TUN_OK" = 0 ] && [ "$WARP_MODE" != "proxy" ]; then
  warn "/dev/net/tun missing — TUN mode impossible here"
  KILL_SWITCH=0
fi
if [ "$IPT_OK" = 0 ]; then
  warn "iptables/ip6tables missing — the kill-switch will be disabled"
  KILL_SWITCH=0
fi
[ "$KILL_SWITCH" = 1 ] && ok "kill-switch available (TUN device + iptables present)" \
  || warn "continuing WITHOUT the kill-switch — manual hop still works"

# ------------------------------------------------------- riseup proxy engine
# The userspace helper is the no-root Riseup path: a small Go launcher that
# execs sing-box built with the OpenVPN endpoint and the strict-TLS patch. It
# is built from a pinned commit when a Go toolchain is available, or installed
# from helpers/riseup-proxy/bin or a checksum-pinned tarball. A missing
# toolchain is not fatal: TUN mode and the rest of the ladder keep working.
RISEUP_PROXY_READY=0
RISEUP_PROXY_DIR="$LIB_DIR/riseup-proxy"
RISEUP_PROXY_ACTIVE=""
if [ -n "${OUC_RISEUP_PROXY_BIN:-}" ]; then
  if [ -x "$OUC_RISEUP_PROXY_BIN" ]; then
    ok "riseup proxy: operator helper $OUC_RISEUP_PROXY_BIN"
    RISEUP_PROXY_READY=1
    RISEUP_PROXY_ACTIVE="$OUC_RISEUP_PROXY_BIN"
  else
    warn "OUC_RISEUP_PROXY_BIN=$OUC_RISEUP_PROXY_BIN is not executable"
  fi
elif [ "$WANT_RISEUP_PROXY" != 0 ]; then
  mkdir -p "$RISEUP_PROXY_DIR"
  _src_prebuilt="$SRC/helpers/riseup-proxy/bin"
  if [ -n "${OUC_RISEUP_PROXY_PREBUILT_URL:-}" ]; then
    say "installing the checksum-pinned Riseup userspace proxy"
    if bash "$SRC/helpers/riseup-proxy/build.sh" \
         --prefix "$RISEUP_PROXY_DIR" \
         --prebuilt "$OUC_RISEUP_PROXY_PREBUILT_URL" \
         --sha256 "${OUC_RISEUP_PROXY_PREBUILT_SHA256:-}" >/dev/null 2>&1; then
      RISEUP_PROXY_READY=1
      RISEUP_PROXY_ACTIVE="$RISEUP_PROXY_DIR/ouc-riseup-proxy"
    else
      warn "prebuilt Riseup proxy failed its checksum or did not install"
    fi
  elif [ -x "$_src_prebuilt/ouc-riseup-proxy" ] && [ -x "$_src_prebuilt/sing-box" ]; then
    install -m 0755 "$_src_prebuilt/ouc-riseup-proxy" \
      "$RISEUP_PROXY_DIR/ouc-riseup-proxy" || true
    install -m 0755 "$_src_prebuilt/sing-box" \
      "$RISEUP_PROXY_DIR/sing-box" || true
    if [ -x "$RISEUP_PROXY_DIR/ouc-riseup-proxy" ] \
       && [ -x "$RISEUP_PROXY_DIR/sing-box" ]; then
      RISEUP_PROXY_READY=1
      RISEUP_PROXY_ACTIVE="$RISEUP_PROXY_DIR/ouc-riseup-proxy"
      ok "riseup proxy: installed prebuilt helper"
    fi
  else
    _go_bin="${GO:-$(command -v go 2>/dev/null || true)}"
    for _cand in /usr/local/go/bin/go "$TARGET_HOME/.local/go/bin/go" \
                 "$TARGET_HOME/go/bin/go"; do
      [ -n "$_go_bin" ] && break
      [ -x "$_cand" ] && _go_bin="$_cand"
    done
    if [ -n "$_go_bin" ] && [ -x "$SRC/helpers/riseup-proxy/build.sh" ]; then
      say "building the Riseup userspace proxy (sing-box, strict TLS)"
      if OUC_RISEUP_BUILD_CACHE="${OUC_RISEUP_BUILD_CACHE:-$STATE_DIR/riseup/build-cache}" \
         GO="$_go_bin" bash "$SRC/helpers/riseup-proxy/build.sh" \
           --prefix "$RISEUP_PROXY_DIR" >/dev/null 2>&1; then
        RISEUP_PROXY_READY=1
        RISEUP_PROXY_ACTIVE="$RISEUP_PROXY_DIR/ouc-riseup-proxy"
      else
        warn "could not build the Riseup userspace proxy (Go, git, patch or network)"
      fi
    elif [ "$WANT_RISEUP_PROXY" = 1 ]; then
      warn "no Go toolchain and no prebuilt helper; --with-riseup-proxy cannot be satisfied"
    else
      say "Riseup userspace proxy skipped (no Go toolchain; TUN mode still works)"
    fi
  fi
  if [ "$RISEUP_PROXY_READY" = 1 ] \
     && [ "${RISEUP_PROXY_ACTIVE##*/}" = "ouc-riseup-proxy" ]; then
    if "$RISEUP_PROXY_ACTIVE" --check >/dev/null 2>&1; then
      ok "riseup proxy: ready ($RISEUP_PROXY_ACTIVE)"
    else
      warn "riseup proxy was installed but its self-check failed"
      RISEUP_PROXY_READY=0
    fi
  fi
else
  say "Riseup userspace proxy skipped (--without-riseup-proxy)"
fi
if [ "$WANT_RISEUP_PROXY" = 1 ] && [ "$RISEUP_PROXY_READY" != 1 ]; then
  die "--with-riseup-proxy was requested but the userspace proxy is not available"
fi
# On a host with no usable TUN device the proxy is the only Riseup mode. Make
# that the persisted default unless the operator chose a mode explicitly.
if [ -z "${OUC_RISEUP_MODE:-}" ] && [ "$TUN_OK" = 0 ] \
   && [ "$RISEUP_PROXY_READY" = 1 ]; then
  export OUC_RISEUP_MODE=proxy
  say "Riseup mode: proxy (no TUN device)"
fi

# ---------------------------------------------------- stop any previous install
# An old supervisor running the old code (or an old systemd unit) would fight
# the new one: two watchers, two rotations, confusing logs.
if command -v systemctl >/dev/null 2>&1; then
  systemctl stop opencode-unlimited.service >/dev/null 2>&1 || true
fi
# the portable daemon runs in-process, so its command line is "start --portable",
# not "supervise": match the whole installed path instead of one subcommand
"${BIN_PATH:-/usr/local/bin/ouc}" stop >/dev/null 2>&1 || true
# Kill ONLY supervisors that run *this* installation's ouc.py. A blanket
# `pkill -f "opencode-unlimited/ouc.py"` also matches a second installation
# (a test sandbox, a staging copy, another user's prefix) and would silently
# take a production daemon down.
for _pid in $(pgrep -f "ouc\.py (start|supervise|bridge)" 2>/dev/null); do
  [ "$_pid" = "$$" ] && continue
  _cmd=$(tr '\0' ' ' < "/proc/$_pid/cmdline" 2>/dev/null) || continue
  case "$_cmd" in
    *"$LIB_DIR/ouc.py"*) ;;
    *) continue ;;
  esac
  _st=$(tr '\0' '\n' < "/proc/$_pid/environ" 2>/dev/null | sed -n 's/^OUC_STATE_DIR=//p' | head -1)
  if [ -n "$_st" ] && [ "$_st" != "$STATE_DIR" ]; then continue; fi
  kill "$_pid" 2>/dev/null || true
done
for _ in $(seq 1 20); do
  _left=0
  for _pid in $(pgrep -f "ouc\.py (start|supervise|bridge)" 2>/dev/null); do
    _cmd=$(tr '\0' ' ' < "/proc/$_pid/cmdline" 2>/dev/null) || continue
    case "$_cmd" in *"$LIB_DIR/ouc.py"*) _left=1 ;; esac
  done
  [ "$_left" = 0 ] && break
  sleep 0.5
done

# ---------------------------------------------------------------- install files
mkdir -p "$LIB_DIR" "$(dirname "$BIN_PATH")" "$STATE_DIR"
# Psiphon owns its config, pidfile, log and datastore under the state dir
# (v2.3.1 ownership rules). Create them now so a fresh install never hits a
# PermissionError on the first `ouc hop --backend psiphon`.
mkdir -p "$STATE_DIR/psiphon/data"
# Riseup owns its OpenVPN config, client bundle and logs there too.
mkdir -p "$STATE_DIR/riseup"

# The daily commands (ouc run / resume / hop / status) run as the *user*, while
# the supervisor runs as root.  The state directory therefore has to stay
# writable by the invoking user: atomic_write_json() creates a temp file next to
# state.json and renames it, so directory ownership — not file ownership — is
# what decides whether `ouc run` works without sudo.  Root keeps full access.
# The same rule covers the psiphon subdirs, and ouc.py chmods its lock files
# 0666 so both the root supervisor and the unprivileged user can flock them.
if [ "$(id -u)" = 0 ]; then
  _OWNER="${SUDO_UID:-}"
  _GROUP="${SUDO_GID:-${SUDO_UID:-}}"
  if [ -n "$_OWNER" ] && [ "$_OWNER" != 0 ] && id -un "$_OWNER" >/dev/null 2>&1; then
    chown "$_OWNER:$_GROUP" "$STATE_DIR" 2>/dev/null || true
    chown -R "$_OWNER:$_GROUP" "$STATE_DIR" 2>/dev/null || true
    chmod 0755 "$STATE_DIR" "$STATE_DIR/psiphon" "$STATE_DIR/psiphon/data" "$STATE_DIR/riseup" 2>/dev/null || true
    ok "state dir owned by $(id -un "$_OWNER") — daily commands work without sudo"
  else
    # installed as real root (not via sudo): keep it usable by everyone who can
    # already read the state, and never leave a lock only root can open.
    chmod 0755 "$STATE_DIR" "$STATE_DIR/psiphon" "$STATE_DIR/psiphon/data" "$STATE_DIR/riseup" 2>/dev/null || true
  fi
fi
install -m 0755 "$SRC/ouc.py" "$LIB_DIR/ouc.py" || die "could not copy ouc.py"
cat > "$BIN_PATH" <<EOF
#!/bin/sh
exec python3 "$LIB_DIR/ouc.py" "\$@"
EOF
chmod 0755 "$BIN_PATH"
install -m 0755 "$SRC/opencode-warp" "$(dirname "$BIN_PATH")/opencode-warp" 2>/dev/null || true
ok "installed $BIN_PATH"

# what the supervisor needs to know: whose log to watch
WARP_MODE_INSTALL="$WARP_MODE" PSIPHON_BY_OUC="$PSIPHON_INSTALLED_BY_OUC" \
  python3 - "$STATE_DIR/config.json" "$TARGET_HOME" "$KILL_SWITCH" <<'PY'
import json, sys, os
path, home, ks = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
cfg = {}
if os.path.exists(path):
    try: cfg = json.load(open(path))
    except Exception: cfg = {}
proxy = os.environ.get("WARP_MODE_INSTALL", "warp") == "proxy"
# psiphon_installed_by_ouc: only remove the binary on uninstall if we put it
# there. A binary the operator placed themselves is never deleted.
psiphon_by_ouc = os.environ.get("PSIPHON_BY_OUC", "0") == "1"
if not psiphon_by_ouc:
    psiphon_by_ouc = bool(cfg.get("psiphon_installed_by_ouc"))
cfg.update({"target_home": home, "kill_switch": ks, "version": "$VERSION",
            "settle": max(8, int(cfg.get("settle", 9))), "cooldown": int(cfg.get("cooldown", 90)),
            "pin": False if proxy else bool(cfg.get("pin", True)),
            "verify": bool(cfg.get("verify", True)),
            "rotation_mode": "auto", "blacklist_ttl": int(cfg.get("blacklist_ttl", 14400)),
            "psiphon_installed_by_ouc": psiphon_by_ouc,
            "warp_mode": os.environ.get("WARP_MODE_INSTALL", "auto")})
# Riseup proxy mode is opt-in. Persist the operator's choice so the root
# supervisor sees it even though install.sh's environment does not survive
# into systemd. An unset variable leaves the existing config untouched.
if os.environ.get("OUC_RISEUP_MODE"):
    cfg["riseup_mode"] = os.environ["OUC_RISEUP_MODE"].strip().lower()
if os.environ.get("OUC_RISEUP_PROXY_BIN"):
    cfg["riseup_proxy_bin"] = os.environ["OUC_RISEUP_PROXY_BIN"]
if os.environ.get("OUC_RISEUP_TLS_SERVER_NAME"):
    cfg["riseup_tls_server_name"] = os.environ["OUC_RISEUP_TLS_SERVER_NAME"]
json.dump(cfg, open(path, "w"), indent=2, sort_keys=True)
PY
chmod 0644 "$STATE_DIR/config.json" 2>/dev/null || true

# ---------------------------------------------------------------- mode choice
MODE="systemd"
if [ "$FORCE_PORTABLE" = 1 ]; then MODE="portable"; fi
if [ "$FORCE_SYSTEMD" != 1 ] && { ! command -v systemctl >/dev/null 2>&1 || [ ! -d /run/systemd/system ]; }; then
  MODE="portable"
fi
if [ "$FORCE_SYSTEMD" = 1 ]; then MODE="systemd"; fi
# A *user* session is irrelevant here: we never touch systemd --user.
say "mode: $MODE$([ "$MODE" = portable ] && echo ' (no systemd session needed)')"
python3 - "$STATE_DIR/config.json" "$MODE" <<'PY_MODE'
import json, sys, os
path, mode = sys.argv[1], sys.argv[2]
cfg = {}
if os.path.exists(path):
    try: cfg = json.load(open(path))
    except Exception: cfg = {}
cfg["mode"] = mode
json.dump(cfg, open(path, "w"), indent=2, sort_keys=True)
PY_MODE

if [ "$MODE" = "systemd" ]; then
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/opencode-unlimited.service" <<EOF
[Unit]
Description=opencode-unlimited supervisor (WARP keepalive, quota rotation, leak guard)
After=network-online.target warp-svc.service
Wants=network-online.target
# never stop trying: a run that must survive hours cannot hit a start limit
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart=$BIN_PATH supervise --foreground
Environment=OUC_STATE_DIR=$STATE_DIR
Environment=OUC_TARGET_HOME=$TARGET_HOME
Environment=OUC_WARP_MODE=$WARP_MODE
Environment=OUC_PROXY_SOCKS_PORT=${OUC_PROXY_SOCKS_PORT:-40000}
Environment=OUC_PROXY_HTTP_PORT=${OUC_PROXY_HTTP_PORT:-8080}
Restart=always
RestartSec=5
TimeoutStopSec=20
ExecStopPost=-$BIN_PATH killswitch off

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload >/dev/null 2>&1
  if systemctl enable --now opencode-unlimited.service >/dev/null 2>&1; then
    ok "systemd unit installed and started"
  else
    warn "could not enable the unit — falling back to portable mode"
    MODE="portable"
  fi
fi

if [ "$MODE" = "portable" ]; then
  # a unit left over from a previous install would start a second supervisor
  if command -v systemctl >/dev/null 2>&1; then
    systemctl disable opencode-unlimited.service >/dev/null 2>&1 || true
    rm -f "$UNIT_DIR/opencode-unlimited.service" 2>/dev/null || true
    systemctl daemon-reload >/dev/null 2>&1 || true
  fi
  OUC_STATE_DIR="$STATE_DIR" OUC_TARGET_HOME="$TARGET_HOME" \
    "$BIN_PATH" start --portable || die "could not start the portable supervisor"
  # Without systemd nobody restarts the supervisor, so install the watchdog:
  # every 2 minutes it checks the heartbeat and starts it back up if it died.
  # (idempotent: `ouc start` refuses a second copy, and `--if-dead` is a no-op
  # when the heartbeat is fresh)
  if [ "${OUC_WATCHDOG:-1}" = 1 ] && command -v crontab >/dev/null 2>&1; then
    ( crontab -l 2>/dev/null | grep -v "opencode-unlimited" ; \
      echo "@reboot OUC_STATE_DIR=$STATE_DIR OUC_TARGET_HOME=$TARGET_HOME OUC_WARP_MODE=$WARP_MODE $BIN_PATH start --portable --if-dead" ; \
      echo "*/2 * * * * OUC_STATE_DIR=$STATE_DIR OUC_TARGET_HOME=$TARGET_HOME OUC_WARP_MODE=$WARP_MODE $BIN_PATH watchdog" \
    ) | crontab - 2>/dev/null && ok "watchdog installed (cron, every 2 minutes)" \
      || warn "could not install the cron watchdog — start it by hand if the supervisor dies"
  elif [ "${OUC_WATCHDOG:-1}" = 1 ]; then
    warn "no crontab: no watchdog. Run 'ouc watchdog' from your own scheduler."
  else
    say "watchdog skipped (OUC_WATCHDOG=0)"
  fi
fi

# ---------------------------------------------------------------- optional wrap
if [ "$WRAP" = 1 ]; then
  entry="$TARGET_HOME/.local/bin/opencode"
  mkdir -p "$(dirname "$entry")"
  if [ -f "$entry" ] && ! grep -q "opencode-warp" "$entry" 2>/dev/null; then
    cp "$entry" "$entry.pre-ouc" 2>/dev/null || true
    say "backed up the previous entry point to $entry.pre-ouc"
  fi
  cat > "$entry" <<EOF
#!/usr/bin/env bash
# installed by $BRAND: pins opencode.ai to IPv6 and execs the real binary.
# This wrapper does not read, rewrite or annotate the program's output.
exec "$(dirname "$BIN_PATH")/opencode-warp" "\$@"
EOF
  chmod 0755 "$entry"
  ok "opencode → IPv6-pinned launcher (backup kept)"
fi

# ---------------------------------------------------------------- verify
echo ""
# ------------------------------------------------------- make the tunnel real
if command -v warp-cli >/dev/null 2>&1 && [ "$WARP_MODE" = "proxy" ]; then
  if ! pgrep -x warp-svc >/dev/null 2>&1; then
    say "starting warp-svc directly (no systemd in this environment)"
    nohup /usr/bin/warp-svc >/var/log/warp-svc-manual.log 2>&1 &
    sleep 4
  fi
fi
if command -v warp-cli >/dev/null 2>&1; then
  tunnel_up() { warp-cli --accept-tos status 2>/dev/null | head -1 | grep -q "Connected"; }
  if [ "$WARP_MODE" = "proxy" ]; then
    warp-cli --accept-tos mode proxy >/dev/null 2>&1 || true
    warp-cli --accept-tos proxy port "${OUC_PROXY_SOCKS_PORT:-40000}" >/dev/null 2>&1 || true
  fi
  warp-cli --accept-tos connect >/dev/null 2>&1 || true
  for _ in $(seq 1 10); do tunnel_up && break; sleep 2; done
  if ! tunnel_up; then
    # never delete a registration that exists: in proxy mode a reconnect can
    # take a few seconds, and deleting it costs a full re-registration
    if ! warp-cli --accept-tos registration show >/dev/null 2>&1; then
      warn "WARP has no registration — creating one"
      for attempt in 1 2 3; do
        if warp-cli --accept-tos registration new >/dev/null 2>&1; then break; fi
        sleep $((3 * attempt))
      done
    else
      say "WARP registration present — reconnecting (not re-registering)"
    fi
    if [ "$WARP_MODE" = "proxy" ]; then
      warp-cli --accept-tos mode proxy >/dev/null 2>&1 || true
      warp-cli --accept-tos proxy port "${OUC_PROXY_SOCKS_PORT:-40000}" >/dev/null 2>&1 || true
    else
      warp-cli --accept-tos mode warp >/dev/null 2>&1 || true
    fi
    warp-cli --accept-tos connect >/dev/null 2>&1 || true
    for _ in $(seq 1 15); do tunnel_up && break; sleep 2; done
  fi
  if tunnel_up; then
    ok "warp tunnel: connected"
  else
    warn "warp tunnel did NOT come up — run: sudo warp-cli --accept-tos registration new && sudo warp-cli --accept-tos connect"
  fi
fi

say "verifying..."
sleep 1
OUC_STATE_DIR="$STATE_DIR" OUC_TARGET_HOME="$TARGET_HOME" "$BIN_PATH" status || true
echo ""
ok "done. Commands:"
say "  sudo ouc status      # health"
say "  ouc hop              # rotate to a fresh /64 now (asks the supervisor)"
say "  ouc hop --backend psiphon   # force the Psiphon fallback engine"
say "  sudo ouc rescue      # emergency: make the network work again"
say "  ouc doctor           # verify WARP + Psiphon readiness"
echo ""
if [ "$WARP_MODE" = "proxy" ]; then
  say "Proxy mode: opencode must use the local bridge. Either run it through the"
  say "launcher (ouc lane <args>) or export it yourself:"
  say "  export HTTPS_PROXY=http://127.0.0.1:${OUC_PROXY_HTTP_PORT:-8080}"
else
  say "Set OUC_DISABLE_KILL_SWITCH=1 in the unit to run without the firewall."
  say "See SECURITY.md for what the repair window exposes."
fi
echo ""
