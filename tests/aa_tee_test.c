/*
 * Host test for aa_hook/aa_tee.c against a fake altscreen_render: a loopback server that reads
 * the stream with the renderer's own reader and acceptance rules (frame_io.c, alt_video_wire.h).
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#undef NDEBUG
#define TEE_HELLO_MS   600u
#define TEE_RETRY_MS   100u
#define AA_TEE_HOLD_MS 400u
#include "../aa_hook/aa_tee.c"
#include "../altscreen_render/frame_io.h"

#include <assert.h>
#include <stdio.h>

int aa_verbose = 1;
static volatile int drops_logged;
static pthread_t writer_thread;
static volatile int writer_seen;
void aa_log(const char *fmt, ...) {
    if (!strncmp(fmt, "tee.drop", 8)) drops_logged++;
    if (!strncmp(fmt, "tee.link open", 13)) {
        writer_thread = pthread_self();
        writer_seen = 1;
    }
}

static const unsigned char SPS_PPS[] = {0, 0, 0, 1, 0x67, 1, 2, 3, 0, 0, 0, 1, 0x68, 4, 5};
static const unsigned char SPS_PPS2[] = {0, 0, 0, 1, 0x67, 1, 2, 9, 0, 0, 0, 1, 0x68, 4, 5};
static const unsigned char IDR[] = {0, 0, 0, 1, 0x65, 0xaa, 0xbb, 0xcc};
static const unsigned char P1[] = {0, 0, 0, 1, 0x41, 0x11};
static const unsigned char P2[] = {0, 0, 0, 1, 0x41, 0x22};

static int lfd;
static uint32_t generation;                     /* of the current connection */
static alt_wire_state_t state;

static int accept_ms(int ms) {
    struct pollfd p = {lfd, POLLIN, 0};
    return poll(&p, 1, ms) > 0 ? accept(lfd, NULL, NULL) : -1;
}
static int readable(int fd, int ms) {
    struct pollfd p = {fd, POLLIN, 0};
    return poll(&p, 1, ms) > 0;
}
static int closed_within(int fd, int ms) {
    unsigned char b[256];
    while (readable(fd, ms))
        if (recv(fd, b, sizeof(b), 0) <= 0) return 1;
    return 0;
}
/* Accept, greet and read the ACK, as serve_client() does. */
static int renderer(void) {
    unsigned char hello[ALT_WIRE_HELLO_SIZE];
    alt_control_record_t rec = {ALT_WIRE_HELLO, 0, ALT_HELLO_STATUS_CAPABILITY};
    unsigned char *buf = NULL;
    uint32_t cap = 0, len;
    alt_frame_meta_t m;
    int fd = accept_ms(2000);
    assert(fd >= 0);
    assert(!readable(fd, 150));                  /* nothing before the greeting */
    assert(alt_control_encode(hello, sizeof(hello), &rec) == sizeof(hello));
    assert(send(fd, hello, sizeof(hello), 0) == (ssize_t)sizeof(hello));
    assert(readable(fd, 1500) && av_read_frame_mode(fd, &buf, &cap, &len, &m, 0) == 0);
    assert(m.flags == ALT_WIRE_INTERNAL_ACK && m.generation);
    generation = m.generation;
    memset(&state, 0, sizeof(state));
    free(buf);
    return fd;
}
static void expect(int fd, unsigned flags, const void *data, size_t size, int line) {
    unsigned char *buf = NULL;
    uint32_t cap = 0, len = 0;
    alt_frame_meta_t m;
    if (!readable(fd, 1500) || av_read_frame_mode(fd, &buf, &cap, &len, &m, state.version) != 0 ||
        alt_wire_accept(&state, len, &m) != 0 || m.generation != generation || m.flags != flags || len != size ||
        memcmp(buf, data, size)) {
        printf("FAIL line %d: flags=%u len=%u\n", line, m.flags, (unsigned)len);
        exit(1);
    }
    free(buf);
}
#define EXPECT(fd, flags, d) expect(fd, flags, d, sizeof(d), __LINE__)
static void status(int fd, unsigned ready) {
    unsigned char b[ALT_WIRE_STATUS_SIZE];
    alt_control_record_t rec = {ALT_WIRE_STATUS, generation, ready};
    assert(alt_control_encode(b, sizeof(b), &rec) == sizeof(b));
    /* Split, as TCP may deliver it. */
    assert(send(fd, b, 5, 0) == 5);
    usleep(20000);
    assert(send(fd, b + 5, sizeof(b) - 5, 0) == (ssize_t)sizeof(b) - 5);
}
static int wanted_becomes(int value) {
    for (int i = 0; i < 100; i++) {
        if (aa_tee_keyframe_wanted() == value) return 1;
        usleep(10000);
    }
    return 0;
}
#define CODEC(d) aa_tee_codec(d, sizeof(d))
#define FRAME(d) aa_tee_frame(d, sizeof(d))

int main(void) {
    struct sockaddr_in sa;
    socklen_t len = sizeof(sa);
    static unsigned char big[300 * 1024], huge[TEE_AU_MAX + 1u];
    uint64_t t0;
    int a, i;

    signal(SIGPIPE, SIG_DFL);                    /* gal's disposition: it ends the process */
    alarm(60);
    lfd = socket(AF_INET, SOCK_STREAM, 0);
    memset(&sa, 0, sizeof(sa));
    sa.sin_family = AF_INET;
    sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    assert(lfd >= 0 && bind(lfd, (struct sockaddr *)&sa, sizeof(sa)) == 0 && listen(lfd, 1) == 0);
    assert(getsockname(lfd, (struct sockaddr *)&sa, &len) == 0);
    FRAME(IDR);                                  /* not started: ignored */
    assert(!head && aa_tee_start(0) == -1 && aa_tee_start(ntohs(sa.sin_port)) == 0);

    /* No stream, no connection: the renderer stays free for CarPlay. */
    CODEC(SPS_PPS);
    FRAME(P1);
    assert(accept_ms(300) < 0);

    /* Configuration, key frame, then live. */
    FRAME(IDR);
    a = renderer();
    EXPECT(a, ALT_WIRE_CONFIG, SPS_PPS);
    EXPECT(a, ALT_WIRE_IDR, IDR);
    FRAME(P1);
    EXPECT(a, 0, P1);
    status(a, 1);
    usleep(150000);
    assert(!aa_tee_keyframe_wanted());

    /* The renderer falls behind: a key frame is wanted until it reports ready again. */
    status(a, 0);
    assert(wanted_becomes(1));
    status(a, 1);
    assert(wanted_becomes(0));

    /* A renderer restart gets the cached group; the request goes with the old link. */
    status(a, 0);
    assert(wanted_becomes(1));
    close(a);
    a = renderer();
    assert(!aa_tee_keyframe_wanted());
    EXPECT(a, ALT_WIRE_CONFIG, SPS_PPS);
    EXPECT(a, ALT_WIRE_IDR, IDR);
    EXPECT(a, 0, P1);
    status(a, 0);                                /* starting up is not falling behind */
    usleep(150000);
    assert(!aa_tee_keyframe_wanted());

    /* gal's decoder changes state: the link ends now and comes back after the hold. */
    t0 = now_ms();
    aa_tee_hold();
    assert(closed_within(a, 300));
    close(a);
    FRAME(P2);
    a = renderer();
    assert(now_ms() - t0 >= AA_TEE_HOLD_MS);
    EXPECT(a, ALT_WIRE_CONFIG, SPS_PPS);
    EXPECT(a, ALT_WIRE_IDR, IDR);
    EXPECT(a, 0, P1);
    EXPECT(a, 0, P2);

    /* The same configuration again changes nothing; a new one needs a new link. */
    CODEC(SPS_PPS);
    FRAME(P1);
    EXPECT(a, 0, P1);
    CODEC(SPS_PPS2);
    FRAME(P1);                                   /* refers to the old stream */
    assert(closed_within(a, 1000));
    close(a);
    FRAME(IDR);
    a = renderer();
    EXPECT(a, ALT_WIRE_CONFIG, SPS_PPS2);
    EXPECT(a, ALT_WIRE_IDR, IDR);

    /* Long moving map: the key frame leaves the cache, a live renderer does not notice. */
    memset(big, 0x5a, sizeof(big));
    memcpy(big, P1, sizeof(P1));
    for (i = 0; i < 40; i++) {                   /* 12 MB, budget 8 MB */
        aa_tee_frame(big, sizeof(big));
        expect(a, 0, big, sizeof(big), __LINE__);
    }
    assert(!aa_tee_keyframe_wanted() && cache_bytes <= TEE_CACHE_BYTES && !head->key);
    /* A new renderer cannot start from what is left and asks. */
    close(a);
    a = renderer();
    assert(wanted_becomes(1));
    assert(!readable(a, 200));
    FRAME(IDR);
    EXPECT(a, ALT_WIRE_CONFIG, SPS_PPS2);
    EXPECT(a, ALT_WIRE_IDR, IDR);
    assert(wanted_becomes(0));

    /* A picture the tee cannot keep: what refers to it is not sent. One log line. */
    memcpy(huge, P1, sizeof(P1));
    aa_tee_frame(huge, sizeof(huge));
    aa_tee_frame(huge, sizeof(huge));
    FRAME(P2);
    assert(aa_tee_keyframe_wanted() && drops_logged == 1 && !readable(a, 200));
    FRAME(IDR);
    EXPECT(a, ALT_WIRE_IDR, IDR);
    assert(!aa_tee_keyframe_wanted());

    /* Playback stop ends the link. The next stream carries its parameter sets inline. */
    aa_tee_reset("test");
    assert(closed_within(a, 1000));
    close(a);
    FRAME(IDR);                                  /* no configuration known */
    assert(accept_ms(300) < 0);
    {
        unsigned char inline_idr[sizeof(SPS_PPS) + sizeof(IDR)];
        memcpy(inline_idr, SPS_PPS, sizeof(SPS_PPS));
        memcpy(inline_idr + sizeof(SPS_PPS), IDR, sizeof(IDR));
        FRAME(inline_idr);
        a = renderer();
        EXPECT(a, ALT_WIRE_CONFIG, SPS_PPS);
        EXPECT(a, ALT_WIRE_IDR, inline_idr);
    }
    /* A restart without a stop keeps a configuration that arrived just before it. */
    CODEC(SPS_PPS2);
    aa_tee_next_playback("fresh");
    assert(closed_within(a, 1000));
    close(a);
    FRAME(IDR);
    a = renderer();
    EXPECT(a, ALT_WIRE_CONFIG, SPS_PPS2);
    EXPECT(a, ALT_WIRE_IDR, IDR);

    /* SPS and PPS in two messages. */
    aa_tee_reset("split");
    assert(closed_within(a, 1000));
    close(a);
    aa_tee_codec(SPS_PPS, 8);
    aa_tee_codec(SPS_PPS + 8, sizeof(SPS_PPS) - 8);
    FRAME(IDR);
    a = renderer();
    EXPECT(a, ALT_WIRE_CONFIG, SPS_PPS);
    EXPECT(a, ALT_WIRE_IDR, IDR);

    /* SIGPIPE at the writer thread and a reset link cost only that link. */
    assert(writer_seen && !pthread_equal(writer_thread, pthread_self()));
    assert(pthread_kill(writer_thread, SIGPIPE) == 0);
    {
        struct linger rst = {1, 0};
        assert(setsockopt(a, SOL_SOCKET, SO_LINGER, &rst, sizeof(rst)) == 0);
        close(a);
        for (i = 0; i < 10; i++) FRAME(P2);
    }
    /* A renderer that accepts but serves another client: given up, then tried again. */
    a = accept_ms(2000);
    assert(a >= 0 && closed_within(a, 1500));
    close(a);
    a = renderer();
    EXPECT(a, ALT_WIRE_CONFIG, SPS_PPS);
    EXPECT(a, ALT_WIRE_IDR, IDR);
    close(a);
    puts("aa_tee_test: idle without a stream, config/key frame/live, STATUS, renderer restart, hold, new "
         "configuration, cache budget, lost picture, reset, inline and split parameter sets, SIGPIPE, busy renderer PASS");
    return 0;
}
