/*
 * Android Auto cluster-display hook for gal (libaa_cluster_hook.so).
 * Shared declarations; see aa_hook.c for the overview.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#ifndef AA_HOOK_H
#define AA_HOOK_H

#include <stddef.h>
#include <stdint.h>

/* Optional files on the unit. Every path can be overridden for host tests. */
#define AA_MARKER_DIR          "/mnt/app/root/"
#define AA_MARKER_OFF          AA_MARKER_DIR "aa_cluster.off"          /* no cluster display */
#define AA_MARKER_ABI_TRIAL    AA_MARKER_DIR "aa_cluster.abi_trial"    /* unknown receiver: try anyway */
#define AA_MARKER_NAVXLATE_OFF AA_MARKER_DIR "aa_cluster.navxlate_off" /* leave 0x8006/0x8007 alone */
#define AA_MARKER_RELAYOUT_OFF AA_MARKER_DIR "aa_cluster.relayout_off" /* no per-view 0x8009 */
#ifndef AA_MARKER_REFOCUS_OFF
#define AA_MARKER_REFOCUS_OFF  AA_MARKER_DIR "aa_cluster.keyframe_refocus_off" /* never ask for a key frame */
#endif
#ifndef AA_MARKER_TURNCARD_OFF
#define AA_MARKER_TURNCARD_OFF AA_MARKER_DIR "aa_cluster.turncard_off" /* the phone keeps its turn card */
#endif
#ifndef AA_FILE_DPI
#define AA_FILE_DPI            AA_MARKER_DIR "aa_cluster.dpi"          /* one number, 80..400 */
#endif
#ifndef AA_FILE_INSETS
#define AA_FILE_INSETS         AA_MARKER_DIR "aa_cluster.insets"       /* see aa_uiconfig.c */
#endif

#define AA_LOG_PATH "/tmp/aa_cluster_hook.log"
#ifndef AA_UNPINNED_PATH
#define AA_UNPINNED_PATH "/tmp/aa_cluster.unpinned"                    /* unvalidated gal on trial */
#endif
/* Records shared with Java. */
#ifndef AA_LANES_PATH
#define AA_LANES_PATH "/tmp/aa_lanes"
#endif
#ifndef AA_VIEW_PATH
#define AA_VIEW_PATH "/tmp/aa_cluster_view"
#endif
/* "pid=<renderer>" while altscreen_render holds a hardware decoder (sink_omx_qnx.c). */
#ifndef AA_HW_ACTIVE_PATH
#define AA_HW_ACTIVE_PATH "/tmp/altscreen_render.hw_active"
#endif
#ifndef AA_HW_YIELD_WAIT_MS
#define AA_HW_YIELD_WAIT_MS 1500u                                      /* longest wait for the renderer */
#endif

/* altscreen_render's video port (ALTAV_PORT in altscreen_render/protocol.h). */
#define AA_RENDER_PORT 19831

/* Cluster stream: H.264 1920x1080 at 30 fps with margins 480 x 540. The phone lays its UI
 * out in the centred 1440x540 viewport, which is the cockpit panel and what
 * altscreen_render shows (alt_viewport.h). Insets and Java records are viewport pixels. */
#define AA_CODEC_RES_1080P 3
#define AA_STREAM_W        1920
#define AA_STREAM_H        1080
#define AA_VIEW_W          1440
#define AA_VIEW_H          540
#define AA_FPS             30
#define AA_DPI_DEFAULT     125   /* the 12.3" 1440x540 panel is ~125 PPI: 1:1 physical size */

extern int aa_verbose;
#define aa_debug(...)                        \
    do {                                     \
        if (aa_verbose) aa_log(__VA_ARGS__); \
    } while (0)
void aa_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
int aa_marker(const char *path);

/* aa_tee.c: hands the pictures to altscreen_render. Producer calls never wait for it. */
int aa_tee_start(int port);
void aa_tee_codec(const void *data, size_t size);
void aa_tee_frame(const void *data, size_t size);
void aa_tee_reset(const char *reason);
void aa_tee_next_playback(const char *reason);
void aa_tee_hold(void);
unsigned aa_nal_types(const void *data, size_t size);
/* 1 while the renderer needs a key frame only the phone can make. Reading it changes nothing. */
int aa_tee_keyframe_wanted(void);

/* aa_focus.c: asks the phone for that key frame. Receiver thread only. */
typedef void (*aa_set_focus_fn)(void *sink, int mode, int unsolicited);
void aa_focus_setup_done(void *sink);
void aa_focus_tick(void *sink, aa_set_focus_fn set_focus);

/* aa_yield.c: keeps the two hardware decoders from changing state together. */
enum { AA_YIELD_NONE = 0, AA_YIELD_RELEASED = 1, AA_YIELD_TIMEOUT = 2 };
int aa_hw_yield(const char *why);

/* aa_navxlate.c */
void aa_nav_translate(unsigned char channel, const void *shared);
int aa_nav_state_to_legacy(const unsigned char *in, unsigned n, unsigned char *out, unsigned max,
                           const char *fallback_road);
int aa_nav_position_to_legacy(const unsigned char *in, unsigned n, unsigned char *out, unsigned max, char *road_out,
                              unsigned road_max);
int aa_nav_state_lanes(const unsigned char *in, unsigned n, char *out);
void aa_nav_set_channel(unsigned channel);

/* aa_uiconfig.c */
int aa_dpi(void);
void aa_uiconfig_sink(void *sink);
void aa_uiconfig_media(void *media);
void aa_relayout_tick(void *sink);

#endif
