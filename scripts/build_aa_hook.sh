#!/bin/bash
# Build the two Android Auto libraries for QNX/ARMv7 in Docker.
#
#   ./scripts/build_aa_hook.sh
#
# Output, for LD_PRELOAD into the stock gal process:
#   build/libaa_cluster_hook.so   cluster display (aa_hook/)
#   build/libaa_wireless.so       wireless sessions (aa_wireless/)
# No other script calls this one and no installer ships its output.
# Same image as the other native builds (scripts/qnx_toolchain.sh).
set -e

[ "$#" -eq 0 ] || { echo "usage: ./scripts/build_aa_hook.sh"; exit 2; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
. "$SCRIPT_DIR/qnx_toolchain.sh"
IMG="qnx65-armv7-toolchain:$(resolve_qnx_toolchain_variant)"
OUT="$PROJECT_DIR/build"

if ! docker image inspect "$IMG" >/dev/null 2>&1; then
    echo "ERROR: docker image '$IMG' not found."
    echo "Build it once from https://github.com/luka-dev/qnx65-armv7-toolchain :  ./host-scripts/qnx-run.sh build"
    exit 1
fi

echo "=== Android Auto Hook Build (Docker $IMG) ==="

DOCKER_USER_ARGS=()
DOCKER_UID="$(resolve_docker_build_user)"
[ -n "$DOCKER_UID" ] && DOCKER_USER_ARGS=(--user "$DOCKER_UID")
rm -f "$OUT/libaa_cluster_hook.so" "$OUT/libaa_wireless.so"

docker run --rm --platform=linux/amd64 "${DOCKER_USER_ARGS[@]}" -v "$PROJECT_DIR":/src "$IMG" bash -c '
  set -e
  export PATH=/opt/qnx650/host/linux/x86/usr/bin:$PATH
  export QNX_HOST=/opt/qnx650/host/linux/x86 QNX_TARGET=/opt/qnx650/target/qnx6
  CC=arm-unknown-nto-qnx6.5.0eabi-gcc
  NM=arm-unknown-nto-qnx6.5.0eabi-nm
  # build <library> <directory> <source...>
  build() {
    SO=$1; MAP=/src/$2/${2##*/}.exports.map
    cd /src/$2; shift 2
    $CC -shared -fPIC -O2 -g -std=gnu99 -Wall -Wextra -Werror -fvisibility=hidden -D__QNX__ "$@" \
        -Wl,-soname,$SO -Wl,--version-script=$MAP -lsocket -o /tmp/$SO
    # A preloaded library replaces every symbol it exports, so the set is exact.
    awk "/global:/{g=1;next} /local:/{g=0} g{gsub(/[;[:space:]]/,\"\"); if(length) print}" $MAP | sort > /tmp/want
    $NM -D --defined-only /tmp/$SO | awk "NF >= 3 { print \$3 }" | sort > /tmp/have
    diff -u /tmp/want /tmp/have || { echo "REJECTED: $SO dynamic exports differ from $MAP"; exit 1; }
    # Emulated TLS crashes a preloaded library on QNX 6.5.
    if $NM /tmp/$SO | grep -i emutls; then echo "REJECTED: $SO has emutls symbols"; exit 1; fi
  }
  build libaa_cluster_hook.so aa_hook \
      aa_hook.c aa_tee.c aa_navxlate.c aa_uiconfig.c aa_yield.c aa_focus.c
  build libaa_wireless.so aa_wireless usb_over_tcp.c
  cp /tmp/libaa_cluster_hook.so /tmp/libaa_wireless.so /src/build/
'

for library in libaa_cluster_hook.so libaa_wireless.so; do
    test -s "$OUT/$library"
    echo "built: $OUT/$library"
done
