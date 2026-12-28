#!/bin/bash
# carplay_boot_guard.sh on a fake unit, one "run" per boot, with seconds instead of minutes:
# three failed boots in a row take the jar out, a good boot clears the count, a boot that is
# cut short counts as failed, and boot.sh gets its line once and loses it again.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
SRC=$ROOT/deploy/smartphone_integrator/carplay_boot_guard.sh
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
fail() { echo "FAIL ($sh): $1"; exit 1; }
U=$T/u; JARS=$U/mnt/app/eso/hmi/lsd/jars; STATE=$U/mnt/persist/carplay; LOG=$U/tmp/carplay_java.log
JAR=$JARS/carplay_hook.jar
sed -e "s#=/tmp/#=$U/tmp/#; s#=/mnt/#=$U/mnt/#" -e "s#^PATH=#PATH=$T/bin:#" -e 's/^TICK=[0-9]*/TICK=0.01/; s/^UP_TICKS=[0-9]*/UP_TICKS=5/; s/^STABLE=[0-9]*/STABLE=0.2/' \
    "$SRC" > "$T/guard.sh"
mkdir "$T/bin"; printf '#!/bin/sh\nexit 0\n' > "$T/bin/mount"; chmod +x "$T/bin/mount"
sed 's/^STABLE=.*/STABLE=3/' "$T/guard.sh" > "$T/guard_cut.sh"
export PATH=$T/bin:$PATH

boot() {   # boot good|rotated|stuck|cut
    rm -f "$LOG" "$LOG.1"
    case $1 in
        good) echo '[CP/W][CarPlayApp] transport up (bus always-on) build=x' > "$LOG"; "$sh" "$T/guard.sh" run ;;
        rotated) echo 'transport up' > "$LOG.1"; echo more > "$LOG"; "$sh" "$T/guard.sh" run ;;
        stuck) "$sh" "$T/guard.sh" run ;;
        cut) echo 'transport up' > "$LOG"   # the interface starts, then the supervision resets the unit
             local before; before=$(marks)
             "$sh" "$T/guard_cut.sh" run &
             for _ in $(seq 250); do [ "$(marks)" = "$before" ] || break; sleep 0.02; done
             sleep 0.1; kill -9 $!; wait $! 2>/dev/null || true ;;
    esac
}
marks() { find "$STATE" -name 'boot_fail.*' | wc -l | tr -d ' '; }

# the message the guard waits for, at a level that is logged by default
grep -q 'Log\.w(TAG, "transport up' "$ROOT/java_patch/com/luka/carplay/core/CarPlayApp.java" ||
    { echo "FAIL: CarPlayApp no longer logs \"transport up\" as a warning"; exit 1; }

shells=
for sh in $(command -v mksh || true) $(command -v ksh || true) $(command -v bash); do
    shells="$shells ${sh##*/}"
    rm -rf "$U"; mkdir -p "$JARS" "$STATE" "$U/tmp" "$U/boot"; echo jar > "$JAR"; echo stock > "$JARS/stock.jar"

    boot good; [ "$(marks)" = 0 ] || fail "a good boot leaves a mark"
    boot rotated; [ "$(marks)" = 0 ] || fail "rotated log not read"
    boot stuck; boot cut; [ "$(marks)" = 2 ] || fail "two failed boots leave $(marks) marks"
    boot good; [ "$(marks)" = 0 ] && [ -f "$JAR" ] || fail "a good boot does not clear the count"
    boot stuck; boot stuck; [ -f "$JAR" ] || fail "Java off after two failed boots"
    boot stuck
    [ ! -f "$JAR" ] && [ "$(cat "$JAR.carplay-safe")" = jar ] || fail "Java still on after three failed boots"
    [ -f "$STATE/safe_mode" ] && [ "$(marks)" = 0 ] && [ -f "$JARS/stock.jar" ] || fail "wrong state in safe mode"
    boot stuck; [ "$(marks)" = 0 ] || fail "boots are counted without our Java"
    # three boots that reset before the time limit: the fourth one turns it off right away
    mv "$JAR.carplay-safe" "$JAR"; boot cut; boot cut; boot cut
    [ -f "$JAR" ] || fail "Java off too early"
    boot good; [ ! -f "$JAR" ] || fail "Java still on after three resets"
    # nothing to guard before the installer made its folder
    mv "$JAR.carplay-safe" "$JAR"; rm -rf "$STATE"; boot stuck; [ -f "$JAR" ] && [ ! -d "$STATE" ] || fail "acts without its folder"

    printf '#!/bin/sh\n/etc/boot/startup.sh &\necho done\n' > "$U/boot/boot.sh"; cp "$U/boot/boot.sh" "$T/stock"
    "$sh" "$T/guard.sh" install "$U/boot/boot.sh"; "$sh" "$T/guard.sh" install "$U/boot/boot.sh"
    [ "$(sed -n 3p "$U/boot/boot.sh")" = "$(sed -n "s/^BOOT_LINE='\(.*\)'\$/\1/p" "$SRC")" ] || fail "wrong line in boot.sh"
    [ "$(grep -c boot_guard "$U/boot/boot.sh")" = 1 ] || fail "line added twice"
    "$sh" "$T/guard.sh" rollback "$U/boot/boot.sh"; "$sh" "$T/guard.sh" rollback "$U/boot/boot.sh"
    cmp -s "$U/boot/boot.sh" "$T/stock" || fail "rollback does not restore boot.sh"
    echo 'echo other' > "$U/boot/boot.sh"
    ! "$sh" "$T/guard.sh" install "$U/boot/boot.sh" 2>/dev/null || fail "unknown boot.sh accepted"
    [ "$(cat "$U/boot/boot.sh")" = 'echo other' ] && [ "$(find "$U/boot" -type f | wc -l | tr -d ' ')" = 1 ] || fail "unknown boot.sh changed"
done
echo "boot guard: three failed boots, resets, good boots, boot.sh line:$shells PASS"
