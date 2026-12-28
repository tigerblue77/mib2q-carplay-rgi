/*
 * Asks the phone for a key frame on the cluster stream.
 *
 * Android Auto sends one on its own only every minute or two, so a renderer that needs one
 * would show a still map until then. Reporting NATIVE and 200 ms later PROJECTED video focus
 * for the cluster sink makes the phone restart that stream with a key frame. At most once
 * every 10 s, and only while the renderer still needs one. aa_cluster.keyframe_refocus_off
 * turns it off.
 *
 * Receiver thread only (cluster frame callback and routeMessage), the thread the receiver
 * itself sends from; the stock setVideoFocus(mode, unsolicited) queues the notification.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "aa_hook.h"

#include <time.h>

#define FOCUS_PROJECTED 1
#define FOCUS_NATIVE    2
#ifndef FOCUS_CHECK_MS              /* host tests run these faster */
#define FOCUS_CHECK_MS 300u
#endif
#ifndef REFOCUS_GAP_MS
#define REFOCUS_GAP_MS 10000u
#endif
#ifndef REFOCUS_BACK_MS
#define REFOCUS_BACK_MS 200u
#endif

static uint64_t focus_now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000u + (uint64_t)(t.tv_nsec / 1000000L);
}

static void *ready_sink;            /* the phone was told PROJECTED for this sink */
static uint64_t next_check, back_at, last_refocus;

/* secondary_setup sent PROJECTED. Before that a NATIVE from here would be overridden. */
void aa_focus_setup_done(void *sink) {
    ready_sink = sink;
    next_check = back_at = 0;
}

void aa_focus_tick(void *sink, aa_set_focus_fn set_focus) {
    uint64_t now;
    if (!sink || !set_focus || sink != ready_sink) return;
    if (!((const unsigned char *)sink)[4]) {            /* channel closed: next session sets up again */
        ready_sink = NULL;
        return;
    }
    now = focus_now_ms();
    if (back_at && now >= back_at) {
        back_at = 0;
        set_focus(sink, FOCUS_PROJECTED, 1);
        aa_debug("focus.refocus projected (key frame expected)");
    }
    if (now < next_check) return;
    next_check = now + FOCUS_CHECK_MS;
    if (back_at || !aa_tee_keyframe_wanted() || aa_marker(AA_MARKER_REFOCUS_OFF)) return;
    if (last_refocus && now - last_refocus < REFOCUS_GAP_MS) return;
    last_refocus = now;
    back_at = now + REFOCUS_BACK_MS;
    set_focus(sink, FOCUS_NATIVE, 1);
    aa_debug("focus.refocus native for %u ms (renderer needs a key frame)", (unsigned)REFOCUS_BACK_MS);
}
