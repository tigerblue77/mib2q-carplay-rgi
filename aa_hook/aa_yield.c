/*
 * gal's main-screen decoder versus the cluster map's hardware decoder.
 *
 * Both run on the head unit's single video core, and two decoders changing state at the
 * same moment can hang it until the watchdog reboots the unit (kamgurgul/mib2q-carplay
 * issue #14). gal drives its decoder from the stock VideoSink callbacks, so aa_hook.c calls
 * aa_hw_yield() before each of them: the tee lets go of altscreen_render and stays away for
 * a few seconds, and gal waits, at most AA_HW_YIELD_WAIT_MS, until the renderer reports that
 * its decoder is gone.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "aa_hook.h"

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

static uint64_t mono_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000u + (uint64_t)(t.tv_nsec / 1000000L);
}

/* pid in the renderer's file: 0 = none or stale, -1 = present but not readable yet. */
static int active_pid(void) {
    char b[32];
    int fd, pid = 0;
    ssize_t n;
    fd = open(AA_HW_ACTIVE_PATH, O_RDONLY);
    if (fd < 0) return 0;
    n = read(fd, b, sizeof(b) - 1u);
    close(fd);
    if (n <= 0) return -1;                                     /* being written: treat as active */
    b[n] = 0;
    if (sscanf(b, "pid=%d", &pid) != 1 || pid <= 0) return -1;
    if (kill((pid_t)pid, 0) != 0 && errno == ESRCH) return 0;  /* that renderer is gone */
    return pid;
}

int aa_hw_yield(const char *why) {
    uint64_t t0 = mono_ms();
    int pid;

    aa_tee_hold();
    pid = active_pid();
    if (!pid) return AA_YIELD_NONE;
    while (pid && mono_ms() - t0 < AA_HW_YIELD_WAIT_MS) {
        usleep(20000);
        pid = active_pid();
    }
    if (pid) {
        aa_log("hw.yield why=%s renderer=%d still holds the decoder after %u ms; continuing", why, pid,
               (unsigned)AA_HW_YIELD_WAIT_MS);
        return AA_YIELD_TIMEOUT;
    }
    aa_debug("hw.yield why=%s released in %llu ms", why, (unsigned long long)(mono_ms() - t0));
    return AA_YIELD_RELEASED;
}
