#!/bin/sh
# aa_startup.sh (children.gal wrapper) in a sandbox with a fake gal and renderer monitor,
# under every shell here (QNX 6.5 /bin/sh is pdksh). gal must start in every case.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
SRC=$ROOT/deploy/smartphone_integrator/aa_startup.sh
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL ($sh): $1"; [ ! -f "$T/s/wlog" ] || cat "$T/s/wlog"; exit 1; }

setup() {
    rm -rf "$T/s"; mkdir -p "$T/s/apps" "$T/s/hooks" "$T/s/markers"
    cat > "$T/s/apps/gal" <<'EOF'
#!/bin/sh
{ echo "pid=$$"; echo "pwd=$(pwd)"; echo "args=$*"; echo "ldpath=${LD_LIBRARY_PATH:-}"
  echo "preload=${LD_PRELOAD:-}"; echo "hook=${AA_CLUSTER_HOOK:-}"; } > "$OUT"
[ -n "${HOOK_LOADS:-}" ] && [ -n "${AA_HOOK_PENDING:-}" ] && rm -f "$AA_HOOK_PENDING"
exit 0
EOF
    cat > "$T/s/hooks/carplay_monitor.sh" <<'EOF'
#!/bin/sh
{ echo "gen=$1"; echo "owner=$(cat "$OWNER_FILE")"; echo "preload=${LD_PRELOAD:-}"
  echo "hook=${AA_CLUSTER_HOOK:-}"; echo "ldpath=$LD_LIBRARY_PATH"; } > "$MON.tmp"
mv "$MON.tmp" "$MON"
EOF
    : > "$T/s/hooks/carplay_processes.sh"
    cp "$T/empty.so" "$T/s/hooks/libaa_cluster_hook.so"
    cp "$T/empty.so" "$T/s/hooks/libaa_wireless.so"
    : > "$T/s/markers/android_auto.on"
    chmod +x "$T/s/apps/gal" "$T/s/hooks/carplay_monitor.sh"
}

# gal's record is in $T/out, the monitor's in $T/mon. LOADS= : the hook never gets loaded.
run() {
    rm -f "$T/out" "$T/mon"
    ( cd /
      OUT=$T/out MON=$T/mon HOOK_LOADS=${LOADS-1} GALDIR=$T/s/apps H=$T/s/hooks MARKERS=$T/s/markers \
      WLOG=${WLOG_PATH:-$T/s/wlog} OWNER_FILE=$T/s/owner PENDING=${PENDING_PATH:-$T/s/pending} \
      LD_LIBRARY_PATH=/gal/libs "$sh" "$SRC" -x "a b" )
}
has() { grep -q "^$1\$" "$T/out"; }
gal_ok() { has "args=-x a b" && has "pwd=$T/s/apps" && has "ldpath=/gal/libs" || fail "$1: gal not started as stock does"; }
hooked() { gal_ok "$1"; has "preload=$T/s/hooks/libaa_cluster_hook.so" && has "hook=1" || fail "$1: hook not preloaded"; }
unhooked() { gal_ok "$1"; has "preload=" && has "hook=" || fail "$1: hook preloaded"; }
wireless() { gal_ok "$1"; has "preload=$2" && has "hook=$3" || fail "$1: wrong libraries"; }
wait_mon() { i=0; while [ ! -s "$T/mon" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done; }

shells=
echo "int aa_empty;" | ${CC:-cc} -shared -fPIC -x c - -o "$T/empty.so"
for sh in /bin/ksh /bin/mksh /usr/bin/mksh /bin/dash /bin/bash; do
    [ -x "$sh" ] || continue
    shells="$shells $sh"

    setup; run; hooked "on"
    wait_mon
    pid=$(sed -n 's/^pid=//p' "$T/out")
    grep -q "^gen=$pid\$" "$T/mon" && grep -q "^owner=$pid\$" "$T/mon" || fail "monitor does not follow gal's pid"
    grep -q '^preload=$' "$T/mon" && grep -q '^hook=$' "$T/mon" || fail "monitor got the hook's environment"
    grep -q '^ldpath=/mnt/app/root/lib-target:' "$T/mon" || fail "monitor library path"
    [ ! -e "$T/s/pending" ] || fail "pending file left by a good start"
    run; hooked "second start"

    LOADS= run; hooked "hook that fails to load"
    run; unhooked "after a failed load"
    run; unhooked "after a failed load, again"
    rm "$T/s/pending"; run; hooked "after a reboot"

    : > "$T/s/markers/aa_cluster.off"; run; unhooked "aa_cluster.off"
    wait_mon; [ -s "$T/mon" ] || fail "guidance lost its renderers with aa_cluster.off"

    setup; rm "$T/s/markers/android_auto.on"; run; unhooked "without android_auto.on"
    sleep 0.2
    [ ! -e "$T/mon" ] && [ ! -e "$T/s/wlog" ] && [ ! -e "$T/s/owner" ] || fail "something ran without android_auto.on"

    setup; rm "$T/s/hooks/libaa_cluster_hook.so"; run; unhooked "no hook"
    setup; rm "$T/s/hooks/carplay_monitor.sh"; run; hooked "no monitor"
    setup; WLOG_PATH=$T/none/wlog run 2>/dev/null; hooked "log not writable"
    setup; PENDING_PATH=$T/none/pending run; unhooked "pending file not writable"
    setup; rm -r "$T/s/hooks"; run; unhooked "nothing installed"

    # Over Wi-Fi: one more library. The cable cases above never load it.
    export AA_WIRELESS_MODE=1
    setup; run; wireless "wireless" "$T/s/hooks/libaa_wireless.so:$T/s/hooks/libaa_cluster_hook.so" 1
    : > "$T/s/markers/aa_cluster.off"; run; wireless "wireless, no cluster" "$T/s/hooks/libaa_wireless.so" ""
    LOADS= run; run; unhooked "wireless, after a failed load"
    setup; rm "$T/s/hooks/libaa_wireless.so"; run; hooked "wireless library missing"
    setup; rm "$T/s/markers/android_auto.on"; run; unhooked "wireless without android_auto.on"
    unset AA_WIRELESS_MODE

    setup; rm "$T/s/apps/gal"
    rc=0; run 2>/dev/null || rc=$?
    [ $rc -ne 0 ] || fail "missing gal reported as success"
done
[ -n "$shells" ] || { echo "no shell to test with"; exit 1; }

# Only what starts differs from the stock child.
python3 - "$ROOT/deploy/smartphone_integrator" <<'EOF'
import json, sys
ours, stock = (json.load(open(f"{sys.argv[1]}/{n}.json")) for n in ("aa_child", "aa_child_stock"))
assert ours.pop("exec") == "aa_startup.sh" and ours.pop("path") == "/mnt/app/root/hooks"
assert stock.pop("exec") == "gal" and stock.pop("path") == "/mnt/app/eso/bin/apps"
assert ours == stock
EOF
echo "aa_startup.sh:$shells: same process, arguments and environment as stock, hook on/off/missing/failed, monitor PASS"
