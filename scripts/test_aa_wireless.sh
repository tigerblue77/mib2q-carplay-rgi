#!/bin/sh
# Host tests of libaa_wireless.so (aa_wireless/): a USB phone made of a TCP connection.
set -eu
cd "$(dirname "$0")/.."
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT
FLAGS="-std=gnu99 -O1 -g -Wall -Wextra -Werror -D_GNU_SOURCE -Iaa_wireless"
SOURCE=aa_wireless/usb_over_tcp.c
LOG="-DAA_WIRELESS_LOG_PATH=\"$OUT/log\""

if [ "$(uname)" = Linux ]; then
    cc $FLAGS -shared -fPIC -fvisibility=hidden $SOURCE -Wl,--no-undefined \
        -Wl,--version-script=aa_wireless/aa_wireless.exports.map -ldl -lpthread -o "$OUT/usb.so"
    sed -n 's/^ *\(usbd_[a-z_]*\);.*/\1/p' aa_wireless/aa_wireless.exports.map | sort > "$OUT/want"
    nm -D --defined-only "$OUT/usb.so" | awk 'NF >= 3 { print $3 }' | sort > "$OUT/have"
    test -s "$OUT/want"
    cmp "$OUT/want" "$OUT/have" || { echo "exports differ from aa_wireless.exports.map"; exit 1; }
    : > "$OUT/pending"
    AA_HOOK_PENDING="$OUT/pending" LD_PRELOAD="$OUT/usb.so" /bin/true
    [ ! -e "$OUT/pending" ] || { echo "loading the library left AA_HOOK_PENDING"; exit 1; }
fi

for sanitize in address,undefined thread; do
    cc $FLAGS "$LOG" -fsanitize=$sanitize tests/aa_wireless_test.c $SOURCE -lpthread -ldl -o "$OUT/usb"
    "$OUT/usb"
done
