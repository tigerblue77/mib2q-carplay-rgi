#!/bin/sh
# smartphone_integrator child wrapper for Android Auto (children.gal).
# It always ends in the stock gal, as the same process: a switch that is off, a missing
# helper or a hook that failed to load only drops the cluster extras.
#
#   /mnt/app/root/android_auto.on   without it: stock gal, nothing else runs
#   /mnt/app/root/aa_cluster.off    guidance stays, no cluster display
#   /tmp/aa_hook.pending            left by a gal that died while loading a library:
#                                   stock gal until the next reboot
#
# Adapted from kamgurgul/mib2q-carplay (deploy/smartphone_integrator/aa_startup.sh).
# SPDX-License-Identifier: GPL-3.0-or-later

GALDIR=${GALDIR:-/mnt/app/eso/bin/apps}
MARKERS=${MARKERS:-/mnt/app/root}

run_gal() {
    cd "$GALDIR" && exec "$GALDIR/gal" "$@"
    exit 127
}

unset LD_PRELOAD AA_CLUSTER_HOOK AA_HOOK_PENDING
[ -e "$MARKERS/android_auto.on" ] || run_gal "$@"

H=${H:-/mnt/app/root/hooks}
WLOG=${WLOG:-/tmp/aa_wrapper.log}
OWNER_FILE=${OWNER_FILE:-/tmp/aa_supervisor.owner}
PENDING=${PENDING:-/tmp/aa_hook.pending}
# The path the renderers have in a CarPlay session. gal's own also has /mnt/app/armle/graphics.
RENDER_LD_LIBRARY_PATH=/mnt/app/root/lib-target:/eso/lib:/mnt/app/usr/lib:/mnt/app/armle/lib:/mnt/app/armle/lib/dll:/mnt/app/armle/usr/lib

log() { { echo "[aa-startup] $*" >> "$WLOG"; } 2>/dev/null; }

log "===== Android Auto generation pid=$$ ====="

# The CarPlay renderer monitor, with this generation's own owner file.
if [ -x "$H/carplay_monitor.sh" ] && [ -r "$H/carplay_processes.sh" ]; then
    if { echo $$ > "$OWNER_FILE"; } 2>/dev/null; then
        LD_LIBRARY_PATH=$RENDER_LD_LIBRARY_PATH H=$H WLOG=$WLOG OWNER_FILE=$OWNER_FILE \
            "$H/carplay_monitor.sh" $$ </dev/null >>"$WLOG" 2>&1 &
    else
        log "owner file not writable, no renderer monitor"
    fi
else
    log "renderer monitor not installed"
fi

# Libraries to preload. Over Wi-Fi gal also needs the USB phone that stands for the connection;
# smartphone_integrator's adapter says so with AA_WIRELESS_MODE=1. A cable session never loads it.
LIBS=
if [ "${AA_WIRELESS_MODE:-0}" = 1 ]; then
    if [ -r "$H/libaa_wireless.so" ]; then
        LIBS=$H/libaa_wireless.so
    else
        log "wireless library not installed, gal will find no phone"
    fi
fi

HOOK=$H/libaa_cluster_hook.so
CLUSTER=
if [ -e "$MARKERS/aa_cluster.off" ]; then
    log "cluster display off"
elif [ ! -r "$HOOK" ]; then
    log "cluster hook not installed"
else
    CLUSTER=1
    LIBS=${LIBS:+$LIBS:}$HOOK
fi

if [ -z "$LIBS" ]; then
    :
elif [ -e "$PENDING" ]; then
    log "the last gal died while loading a library, stock gal until reboot"
elif ! { echo $$ > "$PENDING"; } 2>/dev/null; then
    log "cannot write $PENDING, stock gal"
else
    # The libraries remove the file once they are loaded.
    [ -z "$CLUSTER" ] || export AA_CLUSTER_HOOK=1
    export AA_HOOK_PENDING="$PENDING" LD_PRELOAD="$LIBS"
fi

run_gal "$@"
