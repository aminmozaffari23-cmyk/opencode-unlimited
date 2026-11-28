#!/usr/bin/env bash
# Build the built-in Riseup userspace proxy.
#
# The helper is a small Go program in this directory. The data plane is
# sing-box with its OpenVPN client endpoint; this script builds sing-box from
# a pinned commit and applies the strict-TLS patch in patches/.
#
# The build is deliberately reproducible and does not download a prebuilt
# binary unless the operator explicitly supplies a URL and SHA-256 checksum.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-$HERE/bin}"
SING_BOX_COMMIT="${SING_BOX_COMMIT:-64417bc8e802367a2fb25edaddf6dee06bbed29c}"
SING_BOX_REPO="${SING_BOX_REPO:-https://github.com/SagerNet/sing-box.git}"
SING_BOX_OPENVPN_VERSION="${SING_BOX_OPENVPN_VERSION:-v0.1.1-0.20261125120933-28a40b4ceb1f}"
CACHE="${OUC_RISEUP_BUILD_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/ouc/riseup-proxy}"
PREBUILT_URL="${OUC_RISEUP_PROXY_PREBUILT_URL:-}"
PREBUILT_SHA256="${OUC_RISEUP_PROXY_PREBUILT_SHA256:-}"
FORCE=0
HELPER_ONLY=0
SING_BOX_ONLY=0

say() { printf '  %s\n' "$*"; }
ok() { printf '  [ok] %s\n' "$*"; }
die() {
  printf '  [error] %s\n' "$*" >&2
  exit 1
}

usage() {
  cat <<EOF
Usage: $0 [options]

Options:
  --prefix DIR       install the helper and sing-box into DIR (default: $PREFIX)
  --force            rebuild even when the cached source or binaries exist
  --helper-only      build only ouc-riseup-proxy
  --sing-box-only    build only sing-box
  --prebuilt URL     install a tarball instead of compiling; requires --sha256
  --sha256 HEX       SHA-256 of the prebuilt tarball
  --clean            remove the build cache and the installed prefix
  -h, --help         show this help

Environment:
  GO                          Go compiler (default: go in PATH)
  SING_BOX_COMMIT             pinned sing-box commit
  SING_BOX_REPO               sing-box git remote
  SING_BOX_OPENVPN_VERSION    pinned sing-openvpn module version
  OUC_RISEUP_BUILD_CACHE      source and module cache
  OUC_RISEUP_PROXY_PREBUILT_URL / OUC_RISEUP_PROXY_PREBUILT_SHA256
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix)
      [ $# -ge 2 ] || die "--prefix needs a directory"
      PREFIX="$2"
      shift 2
      ;;
    --prefix=*)
      PREFIX="${1#*=}"
      shift
      ;;
    --force)
      FORCE=1
      shift
      ;;
    --helper-only)
      HELPER_ONLY=1
      shift
      ;;
    --sing-box-only)
      SING_BOX_ONLY=1
      shift
      ;;
    --prebuilt)
      [ $# -ge 2 ] || die "--prebuilt needs a URL"
      PREBUILT_URL="$2"
      shift 2
      ;;
    --sha256)
      [ $# -ge 2 ] || die "--sha256 needs a digest"
      PREBUILT_SHA256="$2"
      shift 2
      ;;
    --clean)
      rm -rf "$CACHE" "$PREFIX"
      ok "removed $CACHE and $PREFIX"
      exit 0
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      die "unknown option: $1"
      ;;
  esac
done

if [ "$HELPER_ONLY" = 1 ] && [ "$SING_BOX_ONLY" = 1 ]; then
  die "--helper-only and --sing-box-only are mutually exclusive"
fi

install_prebuilt() {
  [ -n "$PREBUILT_URL" ] || die "no prebuilt URL"
  [ -n "$PREBUILT_SHA256" ] || die "a prebuilt download requires --sha256"
  command -v curl >/dev/null 2>&1 || die "curl is required for --prebuilt"
  command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required for --prebuilt"
  command -v tar >/dev/null 2>&1 || die "tar is required for --prebuilt"
  local tmp
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/ouc-riseup-prebuilt.XXXXXX")"
  trap 'rm -rf "$tmp"' RETURN
  say "downloading the prebuilt Riseup proxy"
  curl -fsSL --retry 3 --max-time 300 "$PREBUILT_URL" -o "$tmp/package.tar.gz" ||
    die "could not download $PREBUILT_URL"
  printf '%s  %s\n' "$PREBUILT_SHA256" "$tmp/package.tar.gz" | sha256sum -c - >/dev/null ||
    die "prebuilt checksum does not match"
  tar -xzf "$tmp/package.tar.gz" -C "$tmp"
  local helper singbox
  helper="$(find "$tmp" -type f -name ouc-riseup-proxy -print -quit)"
  singbox="$(find "$tmp" -type f -name sing-box -print -quit)"
  [ -n "$helper" ] || die "prebuilt archive does not contain ouc-riseup-proxy"
  [ -n "$singbox" ] || die "prebuilt archive does not contain sing-box"
  mkdir -p "$PREFIX"
  install -m 0755 "$helper" "$PREFIX/ouc-riseup-proxy"
  install -m 0755 "$singbox" "$PREFIX/sing-box"
  "$PREFIX/sing-box" version >/dev/null ||
    die "prebuilt sing-box does not run on this host"
  "$PREFIX/sing-box" version 2>&1 | grep -q 'with_openvpn' ||
    die "prebuilt sing-box was built without the openvpn tag"
  ok "installed $PREFIX/ouc-riseup-proxy"
  ok "installed $PREFIX/sing-box"
}

if [ -n "$PREBUILT_URL" ]; then
  install_prebuilt
  exit 0
fi

GO_BIN="${GO:-$(command -v go || true)}"
[ -n "$GO_BIN" ] || die "Go is required to build the helper; install Go or pass --prebuilt URL --sha256 HEX"
[ -x "$GO_BIN" ] || die "GO=$GO_BIN is not executable"
command -v patch >/dev/null 2>&1 || die "patch is required to build the strict sing-box helper"

mkdir -p "$PREFIX"

if [ "$SING_BOX_ONLY" = 0 ]; then
  say "building ouc-riseup-proxy"
  (
    cd "$HERE"
    "$GO_BIN" build -trimpath -buildvcs=false -ldflags '-s -w' \
      -o "$PREFIX/ouc-riseup-proxy" .
  )
  chmod 0755 "$PREFIX/ouc-riseup-proxy"
  ok "installed $PREFIX/ouc-riseup-proxy"
fi

if [ "$HELPER_ONLY" = 0 ]; then
  command -v git >/dev/null 2>&1 || die "git is required to fetch the pinned sing-box source"
  SRC="$CACHE/sing-box-$SING_BOX_COMMIT"
  if [ ! -d "$SRC/.git" ] || [ "$FORCE" = 1 ]; then
    say "fetching sing-box $SING_BOX_COMMIT"
    rm -rf "$SRC"
    mkdir -p "$SRC"
    git -C "$SRC" init -q
    git -C "$SRC" remote add origin "$SING_BOX_REPO"
    if ! git -C "$SRC" fetch --depth 1 origin "$SING_BOX_COMMIT" >/dev/null 2>&1; then
      rm -rf "$SRC"
      git clone --filter=blob:none "$SING_BOX_REPO" "$SRC"
      git -C "$SRC" checkout --detach "$SING_BOX_COMMIT"
    fi
    git -C "$SRC" checkout -q --detach FETCH_HEAD 2>/dev/null || true
  fi
  actual="$(git -C "$SRC" rev-parse HEAD)"
  [ "$actual" = "$SING_BOX_COMMIT" ] ||
    die "sing-box source is at $actual, expected $SING_BOX_COMMIT"

  command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required to validate the strict-TLS patch"
  PATCH_HASH="$(sha256sum "$HERE/patches/sing-openvpn-strict-tls.patch" | cut -d' ' -f1)"
  OVPN_SRC="$CACHE/sing-openvpn-$SING_BOX_OPENVPN_VERSION"
  if [ ! -d "$OVPN_SRC" ] || [ "$FORCE" = 1 ] ||
    [ "$(cat "$OVPN_SRC/.ouc-patch" 2>/dev/null || true)" != "$PATCH_HASH" ]; then
    say "fetching sing-openvpn $SING_BOX_OPENVPN_VERSION"
    (
      cd "$SRC"
      "$GO_BIN" mod download "github.com/sagernet/sing-openvpn@$SING_BOX_OPENVPN_VERSION"
    )
    OVPN_DIR="$(cd "$SRC" && "$GO_BIN" list -m -f '{{.Dir}}' github.com/sagernet/sing-openvpn)"
    [ -n "$OVPN_DIR" ] && [ -d "$OVPN_DIR" ] || die "could not locate the sing-openvpn module"
    rm -rf "$OVPN_SRC"
    cp -a "$OVPN_DIR" "$OVPN_SRC"
    chmod -R u+w "$OVPN_SRC"
    patch -p1 -d "$OVPN_SRC" <"$HERE/patches/sing-openvpn-strict-tls.patch"
    grep -q 'InsecureSkipVerify: false' "$OVPN_SRC/tls_config.go" ||
      die "strict-TLS patch did not set InsecureSkipVerify: false"
    if grep -q 'InsecureSkipVerify: true' "$OVPN_SRC/tls_config.go"; then
      die "strict-TLS patch left InsecureSkipVerify: true in place"
    fi
    printf '%s\n' "$PATCH_HASH" >"$OVPN_SRC/.ouc-patch"
    ok "applied the strict-TLS patch"
  fi

  STAMP="$PREFIX/.sing-box.stamp"
  WANT="$SING_BOX_COMMIT $SING_BOX_OPENVPN_VERSION $PATCH_HASH"
  if [ -x "$PREFIX/sing-box" ] && [ "$FORCE" = 0 ] &&
    [ "$(cat "$STAMP" 2>/dev/null || true)" = "$WANT" ]; then
    ok "sing-box is already built for $SING_BOX_COMMIT"
  else
    say "building sing-box with the OpenVPN endpoint"
    (
      cd "$SRC"
      cp -f go.mod go.strict.mod
      cp -f go.sum go.strict.sum
      "$GO_BIN" mod edit -modfile=go.strict.mod \
        -replace "github.com/sagernet/sing-openvpn=$OVPN_SRC"
      CGO_ENABLED=0 "$GO_BIN" build -modfile=go.strict.mod \
        -tags with_openvpn -trimpath -buildvcs=false -ldflags '-s -w' \
        -o "$PREFIX/sing-box" ./cmd/sing-box
    )
    chmod 0755 "$PREFIX/sing-box"
    "$PREFIX/sing-box" version >/dev/null ||
      die "the built sing-box does not run"
    "$PREFIX/sing-box" version 2>&1 | grep -q 'with_openvpn' ||
      die "the built sing-box is missing the openvpn tag"
    printf '%s\n' "$WANT" >"$STAMP"
    ok "installed $PREFIX/sing-box"
  fi
fi

ok "Riseup userspace proxy is ready in $PREFIX"
