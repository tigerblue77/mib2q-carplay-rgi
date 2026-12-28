/*
 * Host test for aa_hook/aa_focus.c: a key-frame request bounces the cluster sink's video focus
 * (NATIVE, then PROJECTED), once per gap and again only while the request stands; nothing is
 * sent before the sink's setup, on a closed channel, or with the opt-out file.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#undef NDEBUG
#include <assert.h>
#include <stdio.h>
#include <unistd.h>

#define FOCUS_CHECK_MS   20u
#define REFOCUS_GAP_MS   300u
#define REFOCUS_BACK_MS  40u
#include "../aa_hook/aa_focus.c"

int aa_verbose = 1;
void aa_log(const char *fmt, ...) {
    (void)fmt;
}
static int opted_out, wanted, calls, last_mode;
int aa_marker(const char *path) {
    (void)path;
    return opted_out;
}
int aa_tee_keyframe_wanted(void) {
    return wanted;
}
static void fake_focus(void *sink, int mode, int unsolicited) {
    (void)sink;
    assert(unsolicited == 1);
    calls++;
    last_mode = mode;
}
/* Tick every 5 ms, as the receiver thread would. */
static void run(void *sink, unsigned ms) {
    for (unsigned t = 0; t < ms; t += 5) {
        aa_focus_tick(sink, fake_focus);
        usleep(5000);
    }
}

int main(void) {
    unsigned char sink[32] = {0}, next[32] = {0};
    sink[4] = next[4] = 1;              /* channel open */

    wanted = 1;
    run(sink, 60);
    assert(calls == 0);                 /* before setup */
    aa_focus_setup_done(sink);
    opted_out = 1;
    run(sink, 60);
    assert(calls == 0);
    opted_out = 0;
    wanted = 0;
    run(sink, 60);
    assert(calls == 0);

    wanted = 1;
    run(sink, 120);
    assert(calls == 2 && last_mode == FOCUS_PROJECTED);
    wanted = 0;                         /* answered inside the gap: not asked again */
    usleep(300000);
    run(sink, 60);
    assert(calls == 2);
    wanted = 1;                         /* still standing after the gap: asked again */
    run(sink, 400);
    assert(calls == 4 || calls == 6);
    wanted = 0;
    run(sink, 80);
    assert(last_mode == FOCUS_PROJECTED);   /* a bounce always ends on PROJECTED */

    /* A closed channel ends the session, a new sink waits for its own setup. */
    calls = 0;
    usleep(300000);
    sink[4] = 0;
    wanted = 1;
    run(sink, 60);
    sink[4] = 1;
    run(sink, 60);
    run(next, 60);
    assert(calls == 0);
    aa_focus_setup_done(next);
    run(next, 120);
    assert(calls == 2 && last_mode == FOCUS_PROJECTED);
    puts("aa_focus_test: setup gate, opt-out, one bounce per gap, repeat while wanted, closed channel PASS");
    return 0;
}
