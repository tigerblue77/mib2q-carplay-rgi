#!/bin/sh
# Host tests of the Android Auto cluster hook (aa_hook/). No device, no firmware file.
set -eu
cd "$(dirname "$0")/.."
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT
FLAGS="-std=gnu99 -O1 -Wall -Wextra -Werror -Wno-unused-function -D_GNU_SOURCE"
# The receiver looks its own symbols up with dlsym; the tests stand in for it.
case "$(uname)" in Darwin) DYNAMIC= ;; *) DYNAMIC=-rdynamic ;; esac

# The library as gal loads it: one object per file, no symbol left to a test stub.
for source in aa_hook/*.c; do
    cc $FLAGS -fPIC -fvisibility=hidden -c "$source" -o "$OUT/$(basename "$source" .c).o"
done

# A preloaded library replaces what it exports: exactly the functions in the map.
if [ "$(uname)" = Linux ]; then
    cc -shared "$OUT"/*.o -Wl,--version-script=aa_hook/aa_hook.exports.map -Wl,--no-undefined \
        -ldl -lpthread -o "$OUT/hook.so"
    sed -n '/global:/,/local:/s/^ *\(_Z[A-Za-z0-9_]*\);.*/\1/p' aa_hook/aa_hook.exports.map | sort > "$OUT/want"
    nm -D --defined-only "$OUT/hook.so" | awk 'NF >= 3 { print $3 }' | sort > "$OUT/have"
    test -s "$OUT/want"
    cmp "$OUT/want" "$OUT/have" || { echo "aa_hook exports differ from aa_hook.exports.map"; exit 1; }
    # aa_startup.sh: a process that got through loading the library has removed the file.
    : > "$OUT/pending"
    AA_HOOK_PENDING="$OUT/pending" LD_PRELOAD="$OUT/hook.so" /bin/true
    [ ! -e "$OUT/pending" ] || { echo "loading the hook left AA_HOOK_PENDING"; exit 1; }
fi

cc $FLAGS -pthread "-DAA_UNPINNED_PATH=\"$OUT/unpinned\"" tests/aa_hook_gate_test.c -ldl -o "$OUT/gate"
"$OUT/gate"
cc $FLAGS tests/aa_tee_test.c altscreen_render/frame_io.c -lpthread -o "$OUT/tee"
"$OUT/tee"
cc $FLAGS tests/aa_focus_test.c -o "$OUT/focus"
"$OUT/focus"
cc $FLAGS "-DAA_HW_ACTIVE_PATH=\"$OUT/hw_active\"" -DAA_HW_YIELD_WAIT_MS=400u -Iaa_hook \
    tests/aa_yield_test.c aa_hook/aa_yield.c -lpthread -o "$OUT/yield"
"$OUT/yield"
cc $FLAGS $DYNAMIC "-DAA_VIEW_PATH=\"$OUT/view\"" "-DAA_FILE_INSETS=\"$OUT/insets\"" \
    "-DAA_FILE_DPI=\"$OUT/dpi\"" tests/aa_uiconfig_test.c -ldl -o "$OUT/uiconfig"
"$OUT/uiconfig"
cc $FLAGS tests/aa_navxlate_test.c -o "$OUT/navxlate"
"$OUT/navxlate"
python3 tests/test_aa_receiver_profile.py
