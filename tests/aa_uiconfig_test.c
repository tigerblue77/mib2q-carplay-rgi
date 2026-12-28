/*
 * Host test for aa_hook/aa_uiconfig.c: the exact 0x8009 UpdateUiConfigRequest bytes, the
 * connect-time UiConfig in the VideoConfiguration, the view record Java writes and how the
 * presets follow the stock layout, the density and insets files, and the turn-card flag, which
 * never changes in a running session.
 * Build with -DAA_VIEW_PATH / -DAA_FILE_INSETS / -DAA_FILE_DPI pointing at a temp dir.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "../aa_hook/aa_uiconfig.c"

#undef NDEBUG
#include <assert.h>
#include <stdio.h>
#include <sys/stat.h>

int aa_verbose = 1;
void aa_log(const char *fmt, ...) {
    (void)fmt;
}
static int turncard_off;      /* aa_cluster.turncard_off present */
int aa_marker(const char *path) {
    return turncard_off && !strcmp(path, AA_MARKER_TURNCARD_OFF);
}

#define V2(v) (unsigned char)(0x80 | ((v) & 0x7f)), (unsigned char)((v) >> 7)

/* The receiver's operator new, found by heap_copy through dlsym like on the car. */
static unsigned char new_buf[128];
static unsigned new_len;
void *_Znwj(unsigned n) {
    assert(n <= sizeof(new_buf));
    new_len = n;
    return new_buf;
}

/* Independent encoder for the expected bytes. */
static unsigned enc_varint(unsigned char *b, unsigned v) {
    unsigned n = 0;
    while (v >= 0x80u) {
        b[n++] = (unsigned char)(v | 0x80u);
        v >>= 7;
    }
    b[n++] = (unsigned char)v;
    return n;
}
static unsigned enc_insets(unsigned char *o, unsigned char tag, unsigned t, unsigned bo, unsigned l, unsigned r) {
    unsigned char in[20];
    unsigned ni = 0;
    in[ni++] = 0x08;
    ni += enc_varint(in + ni, t);
    in[ni++] = 0x10;
    ni += enc_varint(in + ni, bo);
    in[ni++] = 0x18;
    ni += enc_varint(in + ni, l);
    in[ni++] = 0x20;
    ni += enc_varint(in + ni, r);
    o[0] = tag;
    o[1] = (unsigned char)ni;
    memcpy(o + 2, in, ni);
    return ni + 2;
}
/* Expected UiConfig body for viewport insets t/b/l/r. */
static unsigned want_body(unsigned char *o, unsigned t, unsigned b, unsigned l, unsigned r) {
    unsigned n = 0;
    n += enc_insets(o + n, 0x0a, 270, 270, 240, 240);
    n += enc_insets(o + n, 0x12, t, b, l, r);
    n += enc_insets(o + n, 0x1a, t, b, l, r);
    o[n++] = 0x20;
    o[n++] = UI_THEME_DARK;
    if (conn_turncard) {
        o[n++] = 0x28;
        o[n++] = 5;
    }   /* field 5: the car draws the turn card */
    return n;
}

/* MessageRouter::queueOutgoing, found by relayout_send through dlsym like on the car. */
static int queued;
static unsigned char queued_msg[96];
static unsigned queued_len, queued_channel;
void _ZN13MessageRouter13queueOutgoingEhPvj(void *router, unsigned char channel, void *data, unsigned len) {
    (void)router;
    queued++;
    queued_channel = channel;
    queued_len = len < sizeof(queued_msg) ? len : (unsigned)sizeof(queued_msg);
    memcpy(queued_msg, data, queued_len);
}

static void put(const char *path, const char *text) {
    FILE *f = fopen(path, "w");
    assert(f);
    fputs(text, f);
    fclose(f);
}

/* 0x8009 for a view = header + the UiConfig for viewport insets t/b/l/r. */
static void check_view(int view, unsigned t, unsigned b, unsigned l, unsigned r) {
    unsigned char p[96], want[64];
    unsigned wn = want_body(want, t, b, l, r);
    unsigned n = relayout_message(p, sizeof(p), view);
    assert(n == 4 + wn);
    assert(p[0] == 0x80 && p[1] == 0x09 && p[2] == 0x0a && p[3] == wn);   /* 0x8009, field 1 = UiConfig */
    assert(!memcmp(p + 4, want, wn));
}
static int queued_is(unsigned t, unsigned b, unsigned l, unsigned r) {
    unsigned char want[64];
    unsigned wn = want_body(want, t, b, l, r);
    return queued_len == 4 + wn && !memcmp(queued_msg + 4, want, wn);
}

int main(void) {
    /* The exact wire bytes of the B9 full view, pinned: margins (field 1) 270 270 240 240 around
     * the viewport, then the preset 97 176 350 370 relative to it as content (field 2) and
     * stable (field 3) insets, then the dark theme (field 4). */
    static const unsigned char full_wire[] = {0x80, 0x09,    0x0a, 42,      0x0a, 12, 0x08, V2(270), 0x10, V2(270),
                                              0x18, V2(240), 0x20, V2(240), 0x12, 11, 0x08, 97,      0x10, V2(176),
                                              0x18, V2(350), 0x20, V2(370), 0x1a, 11, 0x08, 97,      0x10, V2(176),
                                              0x18, V2(350), 0x20, V2(370), 0x20, 2};
    unsigned char p[96];

    /* Presets are valid before any connect-time UiConfig ran. */
    assert(relayout_message(p, sizeof(p), 0) == sizeof(full_wire) &&
           !memcmp(p, full_wire, sizeof(full_wire)));
    check_view(0, 97, 176, 350, 370);
    check_view(1, 97, 176, 510, 510);
    check_view(2, 78, 176, 484, 394);
    assert(relayout_message(p, sizeof(p), 3) == 0 &&
           relayout_message(p, sizeof(p), -1) == 0);
    assert(relayout_message(p, 10, 0) == 0);      /* no room: nothing */
    assert(relayout_message(p, sizeof(full_wire) - 1, 0) == 0);   /* never truncated */

    /* View record from Java; missing or garbled = unknown. The 8-byte record of a jar before
     * 1.5 has no geometry: the B9 values. */
    {
        int dx = 0, y = 0;
        unlink(AA_VIEW_PATH);
        assert(view_read(&dx, &y) == -1);
        put(AA_VIEW_PATH, "full   \n");
        assert(view_read(&dx, &y) == 0);
        put(AA_VIEW_PATH, "classic\n");
        assert(view_read(&dx, &y) == 1);
        put(AA_VIEW_PATH, "sport  \n");
        assert(view_read(&dx, &y) == 2 && dx == -476 && y == 26);
        put(AA_VIEW_PATH, "spo");
        assert(view_read(&dx, &y) == -1);
        /* 22 bytes, as AaClusterView.record writes them (tests/AaRouteStateTest.java). */
        put(AA_VIEW_PATH, "sport     -460     18\n");
        assert(view_read(&dx, &y) == 2 && dx == -460 && y == 18);
        put(AA_VIEW_PATH, "classic      0     26\n");
        assert(view_read(&dx, &y) == 1 && dx == 0 && y == 26);
        put(AA_VIEW_PATH, "full      -476     26\n");
        assert(view_read(&dx, &y) == 0 && dx == -476 && y == 26);
        put(AA_VIEW_PATH, "sport     -460    ");            /* mid-write: unknown, B9 values */
        assert(view_read(&dx, &y) == -1 && dx == -476 && y == 26);
        put(AA_VIEW_PATH, "sport     -9999   9999\n");      /* numbers no layout has: B9 values */
        assert(view_read(&dx, &y) == 2 && dx == -476 && y == 26);
    }

    /* The presets follow the layout; geo_dx / geo_y are what a connect or a view change read.
     * Q7 / Q7Sport: map origin row 18 (B9 26) = every window 8 rows lower in the viewport;
     * Sport small stage -460 (B9Sport -476) = the Sport window 16 px further left. */
    geo_dx = -460;
    geo_y = 18;
    check_view(0, 105, 168, 350, 370);
    check_view(2, 86, 168, 468, 410);
    geo_dx = 0;
    geo_y = 26;                    /* B9 classic skin: no Sport shift to apply */
    check_view(0, 97, 176, 350, 370);
    check_view(1, 97, 176, 510, 510);
    geo_dx = -476;
    geo_y = 300;                /* would push an inset below 0: that axis stays */
    check_view(2, 78, 176, 484, 394);
    geo_dx = 1000;
    geo_y = 26;
    check_view(2, 78, 176, 484, 394);
    geo_dx = -476;
    geo_y = 26;

    /* Connect: the VideoConfiguration gets field 11 = UiConfig in its unknown-fields string (a
     * heap string from the receiver's operator new), with field 5 = [5] when the car draws the
     * turn card. The session keeps that flag; the opt-out applies at the next connect. */
    {
        unsigned char vconf[0x40] = {0}, want[64];
        unsigned wn;
        unlink(AA_VIEW_PATH);
        wr(vconf, 0x28, 2);                                  /* not our 1080p configuration */
        apply(vconf, "test");
        assert(rd(vconf, 0x18) == 0 && new_len == 0);
        wr(vconf, 0x28, AA_CODEC_RES_1080P);
        apply(vconf, "test");                                /* no view record: full */
        assert(conn_turncard);
        wn = want_body(want, 97, 176, 350, 370);
        assert(want[wn - 2] == 0x28 && want[wn - 1] == 5);
        assert(rd(vconf, 0x18) == 2 + wn && rd(vconf, 0x1c) == 2 + wn);
        assert(new_len == 2 + wn + 1 && new_buf[0] == 0x5a && new_buf[1] == wn && !memcmp(new_buf + 2, want, wn));
        apply(vconf, "test");                                /* string in use: left alone */
        assert(rd(vconf, 0x18) == 2 + wn);
        turncard_off = 1;
        check_view(1, 97, 176, 510, 510);
        assert(conn_turncard);
        memset(vconf, 0, sizeof(vconf));
        wr(vconf, 0x28, AA_CODEC_RES_1080P);
        apply(vconf, "test");
        assert(!conn_turncard && relayout_message(p, sizeof(p), 0) == sizeof(full_wire) &&
               !memcmp(p, full_wire, sizeof(full_wire)));
        turncard_off = 0;
    }

    /* Density: default 125 (1:1 physical size on the 125 PPI panel); file 80..400. */
    unlink(AA_FILE_DPI);
    assert(aa_dpi() == 125);
    put(AA_FILE_DPI, "140\n");
    assert(aa_dpi() == 140);
    put(AA_FILE_DPI, "999\n");
    assert(aa_dpi() == 125);
    /* Insets override: 12 numbers in viewport pixels, otherwise the presets stay. They are
     * sent as written on every layout. */
    put(AA_FILE_INSETS, "10 20 30 40  11 21 31 41  12 22 32 42\n");
    load_insets();
    check_view(2, 12, 22, 32, 42);
    geo_dx = -460;
    geo_y = 18;
    check_view(2, 12, 22, 32, 42);
    geo_dx = -476;
    geo_y = 26;
    put(AA_FILE_INSETS, "10 20 30\n");                   /* too few: defaults back */
    load_insets();
    check_view(0, 97, 176, 350, 370);
    put(AA_FILE_INSETS, "300 300 0 0  0 0 0 0  0 0 0 0\n");   /* leaves no area: rejected */
    load_insets();
    check_view(0, 97, 176, 350, 370);
    /* Negatives, unsigned wraparound, overflow, non-digits and exact viewport bounds: rejected. */
    put(AA_FILE_INSETS, "-1 0 0 0  0 0 0 0  0 0 0 0\n");
    load_insets();
    check_view(0, 97, 176, 350, 370);
    put(AA_FILE_INSETS, "4294967295 10 0 0  0 0 0 0  0 0 0 0\n");
    load_insets();
    check_view(0, 97, 176, 350, 370);
    put(AA_FILE_INSETS, "2147483648 2147483648 0 0  0 0 0 0  0 0 0 0\n");
    load_insets();
    check_view(0, 97, 176, 350, 370);
    put(AA_FILE_INSETS, "10x 20 30 40  0 0 0 0  0 0 0 0\n");
    load_insets();
    check_view(0, 97, 176, 350, 370);
    put(AA_FILE_INSETS, "99999999999999999999999999999999 0 0 0  0 0 0 0  0 0 0 0\n");
    load_insets();
    check_view(0, 97, 176, 350, 370);
    put(AA_FILE_INSETS, "00000000000000000000000000000001 0 0 0  0 0 0 0  0 0 0 0\n");
    load_insets();
    check_view(0, 97, 176, 350, 370);
    put(AA_FILE_INSETS, "540 0 0 0  0 0 0 0  0 0 0 0\n");
    load_insets();
    check_view(0, 97, 176, 350, 370);
    put(AA_FILE_INSETS, "0 0 1440 0  0 0 0 0  0 0 0 0\n");
    load_insets();
    check_view(0, 97, 176, 350, 370);
    {
        unsigned char big[32];
        assert(insets_field(big, 4, 0x12, 0xffffffffu, 0xffffffffu, 0xffffffffu, 0xffffffffu) == 0);
        assert(insets_field(big, 25, 0x12, 0xffffffffu, 0xffffffffu, 0xffffffffu, 0xffffffffu) == 0);
        assert(insets_field(big, 26, 0x12, 0xffffffffu, 0xffffffffu, 0xffffffffu, 0xffffffffu) == 26);
    }
    unlink(AA_FILE_INSETS);
    unlink(AA_FILE_DPI);

    /* A view change goes out once, on the tick after it was read. */
    {
        unsigned char sink[16] = {0};
        sink[4] = 1;                          /* channel open */
        sink[5] = 64;                         /* cluster video channel */
        wr(sink, 8, 0x1234u);                 /* router (opaque to the fake) */
        conn_view = 0;
        put(AA_VIEW_PATH, "full   \n");
        aa_relayout_tick(sink);
        aa_relayout_tick(sink);
        assert(queued == 0);
        usleep(350000);                       /* past the 300 ms read gate */
        put(AA_VIEW_PATH, "classic\n");
        aa_relayout_tick(sink);
        aa_relayout_tick(sink);
        assert(queued == 1 && queued_channel == 64 && queued_msg[0] == 0x80 && queued_msg[1] == 0x09);
        assert(queued_is(97, 176, 510, 510));

        /* The session connected on the fallback layout (B9Sport numbers) and the
         * stock Q7Sport layout arrives later. Same view, other insets: sent once. */
        usleep(350000);
        put(AA_VIEW_PATH, "sport     -476     26\n");
        aa_relayout_tick(sink);
        aa_relayout_tick(sink);
        assert(queued == 2 && queued_is(78, 176, 484, 394));
        usleep(350000);
        put(AA_VIEW_PATH, "sport     -460     18\n");
        aa_relayout_tick(sink);
        aa_relayout_tick(sink);
        assert(queued == 3 && queued_is(86, 168, 468, 410));
        usleep(350000);
        aa_relayout_tick(sink);               /* unchanged record: nothing more */
        aa_relayout_tick(sink);
        assert(queued == 3);
        /* An insets file is the same on every layout, so a layout change alone sends nothing. */
        put(AA_FILE_INSETS, "10 20 30 40  11 21 31 41  12 22 32 42\n");
        load_insets();
        usleep(350000);
        put(AA_VIEW_PATH, "sport     -476     26\n");
        aa_relayout_tick(sink);               /* the file's Sport row differs from what was sent */
        aa_relayout_tick(sink);
        assert(queued == 4);
        usleep(350000);
        put(AA_VIEW_PATH, "sport     -460     18\n");
        aa_relayout_tick(sink);
        aa_relayout_tick(sink);
        assert(queued == 4);
        unlink(AA_FILE_INSETS);
        load_insets();
        geo_dx = -476;
        geo_y = 26;
    }
    unlink(AA_VIEW_PATH);

    puts("aa_uiconfig_test: wire bytes, view presets on B9/Q7 layouts, connect, turn card, dpi, insets file, "
         "view change PASS");
    return 0;
}
