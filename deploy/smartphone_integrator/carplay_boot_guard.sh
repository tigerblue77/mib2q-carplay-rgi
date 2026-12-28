#!/bin/sh
# Safe mode for our Java: after three boots in a row in which the MMI interface did not come up,
# take the CarPlay jar out of the boot class path, so the next boot runs the stock interface.
#
# boot.sh starts "run" by itself, not through the HMI, so it also works on a unit stuck on the
# Audi logo. Each boot adds a mark; a boot counts as good once our Java logged "transport up"
# (CarPlayApp.startTransport, called when the HMI components start) and the unit then stayed up
# longer than the 70 s HMI supervision period. Installing again turns the Java back on.
#
# Usage: carplay_boot_guard.sh run | install <boot.sh> | rollback <boot.sh>
set -u
PATH=/proc/boot:/bin:/sbin:/usr/bin:/usr/sbin:/mnt/app/armle/bin:/mnt/app/armle/usr/bin:${PATH:-}
export PATH

JARS=/mnt/app/eso/hmi/lsd/jars
STATE=/mnt/persist/carplay
JAVA_LOG=/tmp/carplay_java.log
LIMIT=3        # failed boots in a row
TICK=5         # seconds between two looks
UP_TICKS=60    # 5 min for the interface to start
STABLE=75      # seconds it then has to stay up
BOOT_LINE='[ -x /mnt/app/root/hooks/carplay_boot_guard.sh ] && on -p 10 /mnt/app/root/hooks/carplay_boot_guard.sh run &'

disable_java() {
    mount -uw /mnt/app 2>/dev/null
    for jar in "$JARS/carplay_hook.jar" "$JARS/carplay_hook_cn.jar"; do
        [ ! -f "$jar" ] || mv -f "$jar" "$jar.carplay-safe" || return 1
    done
    echo "CarPlay Java turned off after $LIMIT failed boots. Run the install again to turn it on." > "$STATE/safe_mode"
    rm -f "$STATE"/boot_fail.*
    sync
}

run() {
    [ -f "$JARS/carplay_hook.jar" ] || [ -f "$JARS/carplay_hook_cn.jar" ] || return 0
    # The installer made this folder: seeing it means /mnt/persist is mounted.
    i=0
    while [ ! -d "$STATE" ]; do
        [ $i -lt $UP_TICKS ] || return 0
        i=$((i + 1)); sleep $TICK
    done

    # Empty files instead of a number in a file: a power cut cannot garble them.
    failed=0
    while [ -f "$STATE/boot_fail.$((failed + 1))" ]; do failed=$((failed + 1)); done
    [ $failed -lt $LIMIT ] || { disable_java; return; }
    failed=$((failed + 1))
    : > "$STATE/boot_fail.$failed"; sync

    i=0
    until grep -q 'transport up' "$JAVA_LOG" "$JAVA_LOG.1" 2>/dev/null; do
        if [ $i -ge $UP_TICKS ]; then
            [ $failed -lt $LIMIT ] || disable_java
            return
        fi
        i=$((i + 1)); sleep $TICK
    done
    sleep $STABLE
    rm -f "$STATE"/boot_fail.*; sync
}

# Write boot.sh from the staged copy; it is on disk before the rename.
replace() {
    [ -s "$1.carplay-tmp.$$" ] && sh -n "$1.carplay-tmp.$$" && chmod 755 "$1.carplay-tmp.$$" &&
        sync && mv -f "$1.carplay-tmp.$$" "$1" && sync && return 0
    rm -f "$1.carplay-tmp.$$"
    echo "carplay_boot_guard: could not change $1" >&2
    return 1
}

has_line() { grep -Fqx "$BOOT_LINE" "$1"; }

case ${1:-}:${2:-} in
    run:) run ;;
    install:?*)
        [ -f "$2" ] && [ ! -L "$2" ] && grep -q 'startup\.sh &' "$2" ||
            { echo "carplay_boot_guard: no startup.sh line in $2" >&2; exit 1; }
        has_line "$2" && exit 0
        awk -v line="$BOOT_LINE" '{ print } !done && /startup\.sh &/ { print line; done = 1 }' "$2" > "$2.carplay-tmp.$$"
        replace "$2" ;;
    rollback:?*)
        [ -f "$2" ] && has_line "$2" || exit 0
        awk -v line="$BOOT_LINE" '$0 != line' "$2" > "$2.carplay-tmp.$$"
        replace "$2" ;;
    *) echo "usage: $0 run | install <boot.sh> | rollback <boot.sh>" >&2; exit 2 ;;
esac
