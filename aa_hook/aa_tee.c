/*
 * Android Auto cluster pictures -> altscreen_render.
 *
 * gal's receiver thread hands every access unit (AU) to aa_tee_frame(). It is
 * copied under one short mutex hold and the call returns: the receiver never
 * waits for the renderer. A writer thread connects to the renderer's video port
 * with the same v2 framing as the CarPlay hook (common/alt_video_wire.h).
 *
 * The cache keeps every AU since the last key frame, so a renderer that restarts
 * starts on that key frame. The phone sends one only every minute or two, so on a
 * moving map the oldest AUs, the key frame first, are dropped at the budget: a
 * renderer that is up to date does not notice, a new one needs a key frame.
 *
 * The writer connects only while a stream runs and sends nothing before the
 * renderer's HELLO: the renderer serves one client at a time.
 *
 * aa_tee_keyframe_wanted() tells aa_focus.c to ask the phone for a key frame:
 * after a lost picture, when a renderer connects and the cached key frame is
 * gone, or when one that was showing the map falls behind (STATUS 0). Without a
 * renderer nothing is asked, except after a lost picture.
 *
 * aa_tee_hold() lets go of the renderer while gal's own decoder changes state
 * (aa_yield.c); the cache stays, so the map comes back on its own.
 *
 * Cache and key-frame policy adapted from kamgurgul/mib2q-carplay
 * aa_hook/aa_tee.c, where the tee is the server.
 *
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
#include "aa_hook.h"
#include "../common/alt_control_wire.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define TEE_AU_MAX      (2u * 1024u * 1024u)   /* one AU */
#define TEE_CACHE_BYTES (8u * 1024u * 1024u)   /* ~8 s at the phone's 1080p rate */
#define TEE_CACHE_AUS   512u                   /* the renderer queues 1024 */
#define TEE_CODEC_MAX   4096u                  /* the wire's limit for a config record */
#define TEE_SEND_MS     2000
#ifndef TEE_HELLO_MS                           /* host tests run these faster */
#define TEE_HELLO_MS 2000u
#endif
#ifndef TEE_RETRY_MS
#define TEE_RETRY_MS 1000u
#endif
#ifndef AA_TEE_HOLD_MS
#define AA_TEE_HOLD_MS 3000u
#endif

#define NAL_IDR (1u << 5)
#define NAL_SPS (1u << 7)
#define NAL_PPS (1u << 8)

struct au {
    struct au *next;
    uint64_t seq, received_us;
    size_t size;
    int key;
    unsigned char data[1];
};

/* Everything below is guarded by lock. */
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t more = PTHREAD_COND_INITIALIZER;
static struct au *head, *tail;                 /* oldest .. newest */
static size_t cache_bytes;
static unsigned cache_aus;
static uint64_t next_seq = 1;
static uint64_t epoch = 1;                     /* changes when the current link must end */
static uint64_t hold_until;                    /* no renderer before this time (ms) */
static unsigned char codec[TEE_CODEC_MAX], partial[TEE_CODEC_MAX];
static size_t codec_size, partial_size;
static int codec_fresh;                        /* codec arrived after the last kept AU */
static int need_key = 1;                       /* nothing is kept before the next key frame */
static int stream_lost;                        /* ... because an AU was lost in a running stream */
static int unhealthy;                          /* the renderer stopped keeping up */
static int waits_for_key;                      /* a new renderer, and no key frame in the cache */

static int tee_port;
static clockid_t tee_clock = CLOCK_REALTIME;

static uint64_t now_us(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000u + (uint64_t)(t.tv_nsec / 1000);
}
static uint64_t now_ms(void) {
    return now_us() / 1000u;
}

unsigned aa_nal_types(const void *data, size_t size) {
    const unsigned char *p = data;
    size_t i;
    unsigned types = 0;
    if (!p) return 0;
    for (i = 0; i + 3 < size; ++i)
        if (!p[i] && !p[i + 1] && p[i + 2] == 1) types |= 1u << (p[i + 3] & 31);
    return types;
}

/* ---- cache (caller holds lock) ---- */

static void drop_oldest_locked(void) {
    struct au *a = head;
    head = a->next;
    if (!head) tail = NULL;
    cache_bytes -= a->size;
    cache_aus--;
    free(a);
}

static void clear_locked(void) {
    while (head) drop_oldest_locked();
}

static void set_codec_locked(const unsigned char *data, size_t size) {
    codec_fresh = 1;
    if (codec_size == size && !memcmp(codec, data, size)) return;
    /* The renderer takes a new configuration only on a new connection. */
    memcpy(codec, data, size);
    codec_size = size;
    clear_locked();
    need_key = 1;
    epoch++;
}

/* Parameter sets in front of the first picture of a key frame. */
static size_t inline_codec(const unsigned char *p, size_t size) {
    size_t i;
    for (i = 0; i + 3 < size; ++i)
        if (!p[i] && !p[i + 1] && p[i + 2] == 1) {
            unsigned type = p[i + 3] & 31u;
            if (type >= 1 && type <= 5) return i && !p[i - 1] ? i - 1 : i;
        }
    return 0;
}

/* ---- producer: gal's receiver thread ---- */

void aa_tee_codec(const void *data, size_t size) {
    unsigned types = aa_nal_types(data, size);
    if (!data || !size) return;
    pthread_mutex_lock(&lock);
    /* SPS and PPS normally come together; collect them when they do not. */
    if (types & NAL_SPS) partial_size = 0;
    if (size > sizeof(partial) - partial_size) {
        partial_size = 0;
    } else {
        memcpy(partial + partial_size, data, size);
        partial_size += size;
        if ((aa_nal_types(partial, partial_size) & (NAL_SPS | NAL_PPS)) == (NAL_SPS | NAL_PPS))
            set_codec_locked(partial, partial_size);
    }
    pthread_mutex_unlock(&lock);
}

void aa_tee_frame(const void *data, size_t size) {
    const char *lost = NULL;
    struct au *a = NULL;
    unsigned types;
    int key;
    if (!tee_port || !data || !size) return;
    types = aa_nal_types(data, size);
    key = (types & NAL_IDR) != 0;
    if (size <= TEE_AU_MAX) a = malloc(sizeof(*a) + size);
    if (a) {
        a->next = NULL;
        a->received_us = now_us();
        a->size = size;
        a->key = key;
        memcpy(a->data, data, size);
    }
    pthread_mutex_lock(&lock);
    if (key && (types & (NAL_SPS | NAL_PPS)) == (NAL_SPS | NAL_PPS)) {
        size_t n = inline_codec(data, size);
        if (n && n <= sizeof(codec)) set_codec_locked(data, n);
    }
    if (key ? !codec_size : need_key) {
        ;                                      /* not decodable */
    } else if (!a) {
        /* What follows refers to this picture. The cached group stays usable. */
        lost = size > TEE_AU_MAX ? "picture over 2 MB" : "out of memory";
        need_key = stream_lost = 1;
    } else {
        if (key) {
            clear_locked();
            need_key = stream_lost = 0;
        }
        a->seq = next_seq++;
        if (tail)
            tail->next = a;
        else
            head = a;
        tail = a;
        cache_bytes += size;
        cache_aus++;
        while (head != tail && (cache_bytes > TEE_CACHE_BYTES || cache_aus > TEE_CACHE_AUS)) drop_oldest_locked();
        codec_fresh = 0;
        a = NULL;
    }
    pthread_cond_broadcast(&more);
    pthread_mutex_unlock(&lock);
    free(a);
    if (lost) aa_log("tee.drop %s: waiting for the phone's next key frame", lost);
}

/* caller holds lock */
static void reset_locked(int keep_codec) {
    clear_locked();
    if (!keep_codec) codec_size = partial_size = 0;
    codec_fresh = 0;
    need_key = 1;
    stream_lost = unhealthy = 0;
    epoch++;
    pthread_cond_broadcast(&more);
}

void aa_tee_reset(const char *reason) {
    pthread_mutex_lock(&lock);
    reset_locked(0);
    pthread_mutex_unlock(&lock);
    aa_debug("tee.reset reason=%s", reason);
}

/* A new playback without a stop before it. Its configuration may already be here. */
void aa_tee_next_playback(const char *reason) {
    pthread_mutex_lock(&lock);
    reset_locked(codec_fresh);
    pthread_mutex_unlock(&lock);
    aa_debug("tee.reset reason=%s", reason);
}

void aa_tee_hold(void) {
    pthread_mutex_lock(&lock);
    hold_until = now_ms() + AA_TEE_HOLD_MS;
    epoch++;
    pthread_cond_broadcast(&more);
    pthread_mutex_unlock(&lock);
}

int aa_tee_keyframe_wanted(void) {
    int wanted;
    pthread_mutex_lock(&lock);
    wanted = stream_lost || unhealthy || waits_for_key;
    pthread_mutex_unlock(&lock);
    return wanted;
}

/* ---- writer thread ---- */

struct link {
    int fd;                                    /* -1 = none */
    uint32_t generation;                       /* new for every connection, never 0 */
    uint64_t epoch, cursor;                    /* cursor = last AU sent, 0 = none yet */
    int configured, was_ready;
    unsigned config_size;
    unsigned char config[TEE_CODEC_MAX];
    alt_control_stream_t control;
    unsigned char *buf;                        /* wire header + one AU */
    size_t cap;
    unsigned long sent;
};

static int send_all(int fd, const unsigned char *p, size_t n) {
    uint64_t deadline = now_ms() + TEE_SEND_MS;
    while (n) {
        ssize_t w = send(fd, p, n, 0);         /* QNX io-pkt refuses MSG_NOSIGNAL */
        if (w > 0) {
            p += w;
            n -= (size_t)w;
            continue;
        }
        if (w < 0 && errno == EINTR) continue;
        if (w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) && now_ms() < deadline) {
            struct pollfd pf = {fd, POLLOUT, 0};
            poll(&pf, 1, 100);
            continue;
        }
        return -1;
    }
    return 0;
}

static int superseded(const struct link *l) {
    int changed;
    pthread_mutex_lock(&lock);
    changed = l->epoch != epoch;
    pthread_mutex_unlock(&lock);
    return changed;
}

static void link_close(struct link *l, const char *why) {
    if (l->fd >= 0) close(l->fd);
    l->fd = -1;
    pthread_mutex_lock(&lock);
    unhealthy = waits_for_key = 0;
    pthread_mutex_unlock(&lock);
    aa_debug("tee.link closed reason=%s sent=%lu", why, l->sent);
}

/* What the renderer sent. 0, or -1 when the link is over. */
static int link_read(struct link *l, int ms, int *hello) {
    unsigned char in[64];
    struct pollfd pf = {l->fd, POLLIN, 0};
    alt_control_record_t rec = {0};
    size_t used = 0, took;
    ssize_t n;
    if (poll(&pf, 1, ms) <= 0) return 0;
    n = recv(l->fd, in, sizeof(in), 0);
    if (n < 0) return errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK ? 0 : -1;
    if (n == 0) return -1;
    while (used < (size_t)n) {
        int rc = alt_control_feed(&l->control, in + used, (size_t)n - used, &took, &rec);
        if (rc < 0) return -1;
        used += took;
        if (rc == 0) break;
        if (rec.magic == ALT_WIRE_HELLO) {
            if (hello) *hello = (int)rec.value;
        } else if (rec.magic == ALT_WIRE_STATUS && rec.generation == l->generation) {
            if (rec.value) l->was_ready = 1;
            pthread_mutex_lock(&lock);
            unhealthy = l->was_ready && !rec.value;
            pthread_mutex_unlock(&lock);
        }
    }
    return 0;
}

/* Connect, wait for HELLO, enable STATUS. */
static int link_open(struct link *l) {
    struct sockaddr_in sa;
    unsigned char ack[ALT_WIRE_ACK_SIZE];
    alt_control_record_t rec = {ALT_WIRE_ACK, 0, ALT_CONTROL_ACK_CAPABILITY};
    uint64_t deadline = now_ms() + TEE_HELLO_MS;
    int one = 1, hello = 0, err = 0, flags;
    socklen_t len = sizeof(err);
    struct pollfd pf;

    l->fd = socket(AF_INET, SOCK_STREAM, 0);
    if (l->fd < 0) return -1;
    if (++l->generation == 0) l->generation = 1;
    l->cursor = 0;
    l->sent = 0;
    l->configured = l->was_ready = 0;
    alt_control_reset(&l->control);
    fcntl(l->fd, F_SETFD, FD_CLOEXEC);
    flags = fcntl(l->fd, F_GETFL, 0);
    if (flags < 0 || fcntl(l->fd, F_SETFL, flags | O_NONBLOCK) != 0) goto fail;
    setsockopt(l->fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    memset(&sa, 0, sizeof(sa));
    sa.sin_family = AF_INET;
    sa.sin_port = htons((uint16_t)tee_port);
    sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);   /* never leaves the head unit */
    if (connect(l->fd, (struct sockaddr *)&sa, sizeof(sa)) != 0) {
        if (errno != EINPROGRESS) goto fail;
        pf.fd = l->fd;
        pf.events = POLLOUT;
        pf.revents = 0;
        int n;
        while ((n = poll(&pf, 1, 100)) == 0 || (n < 0 && errno == EINTR))
            if (now_ms() >= deadline || superseded(l)) goto fail;
        if (n < 0 || getsockopt(l->fd, SOL_SOCKET, SO_ERROR, &err, &len) != 0 || err) goto fail;
    }
    while (!hello) {
        if (now_ms() >= deadline || superseded(l) || link_read(l, 100, &hello) != 0) goto fail;
    }
    rec.generation = l->generation;
    if (hello == (int)ALT_HELLO_STATUS_CAPABILITY &&
        (!alt_control_encode(ack, sizeof(ack), &rec) || send_all(l->fd, ack, sizeof(ack)) != 0))
        goto fail;
    aa_debug("tee.link open generation=%u", (unsigned)l->generation);
    return 0;
fail:
    close(l->fd);
    l->fd = -1;
    return -1;
}

static int send_record(struct link *l, size_t size, unsigned flags, uint64_t seq, uint64_t received_us) {
    alt_frame_meta_t m;
    memset(&m, 0, sizeof(m));
    m.version = ALT_WIRE_VERSION;
    m.flags = (uint16_t)flags;
    m.generation = l->generation;
    m.sequence = seq;
    m.received_us = received_us;
    alt_wire_encode(l->buf, (uint32_t)size, &m);
    return send_all(l->fd, l->buf, ALT_WIRE_HEADER_SIZE + size);
}

static int reserve(struct link *l, size_t size) {
    unsigned char *n;
    size += ALT_WIRE_HEADER_SIZE;
    if (size <= l->cap) return 0;
    n = realloc(l->buf, size);
    if (!n) return -1;
    l->buf = n;
    l->cap = size;
    return 0;
}

/* Copies the next AU for this link behind the wire header. Returns its size or 0;
 * caller holds lock. */
static size_t next_au_locked(struct link *l, unsigned *flags, uint64_t *received_us) {
    struct au *a = head;
    waits_for_key = 0;
    if (!a) return 0;
    if (!l->cursor || l->cursor + 1 < a->seq) {    /* new, or fell behind the cache */
        while (a && !a->key) a = a->next;
        if (!a) waits_for_key = 1;
    } else {
        while (a && a->seq <= l->cursor) a = a->next;
    }
    if (!a || reserve(l, a->size) != 0) return 0;
    memcpy(l->buf + ALT_WIRE_HEADER_SIZE, a->data, a->size);
    l->cursor = a->seq;
    *flags = a->key ? ALT_WIRE_IDR : 0;
    *received_us = a->received_us;
    return a->size;
}

/* caller holds lock; returns with it held */
static void wait_locked(unsigned ms) {
    struct timespec until;
    clock_gettime(tee_clock, &until);
    until.tv_sec += ms / 1000u;
    until.tv_nsec += (long)(ms % 1000u) * 1000000L;
    if (until.tv_nsec >= 1000000000L) {
        until.tv_sec++;
        until.tv_nsec -= 1000000000L;
    }
    pthread_cond_timedwait(&more, &lock, &until);
}

/* Configuration first, then the AU in l->buf. */
static int send_au(struct link *l, size_t size, unsigned flags, uint64_t received_us) {
    if (!l->configured) {
        unsigned char rec[ALT_WIRE_HEADER_SIZE + TEE_CODEC_MAX], *au = l->buf;
        int rc;
        memcpy(rec + ALT_WIRE_HEADER_SIZE, l->config, l->config_size);
        l->buf = rec;
        rc = send_record(l, l->config_size, ALT_WIRE_CONFIG, 0, received_us);
        l->buf = au;
        if (rc != 0) return -1;
        l->configured = 1;
    }
    return send_record(l, size, flags, l->cursor, received_us);
}

static void *writer(void *arg) {
    static struct link l;
    uint64_t retry_at = 0;
    unsigned retry_ms = TEE_RETRY_MS;
    sigset_t pipe_sig;
    (void)arg;
    l.fd = -1;
    /* The renderer closing its end raises SIGPIPE in the sending thread, and gal keeps
     * the default action: it would end the whole Android Auto session. */
    sigemptyset(&pipe_sig);
    sigaddset(&pipe_sig, SIGPIPE);
    pthread_sigmask(SIG_BLOCK, &pipe_sig, NULL);

    for (;;) {
        uint64_t now, received_us = 0;
        unsigned flags = 0;
        size_t n;

        pthread_mutex_lock(&lock);
        if (l.fd < 0) {
            while (!head) pthread_cond_wait(&more, &lock);
            now = now_ms();
            if (now < hold_until || now < retry_at) {
                wait_locked(50);
                pthread_mutex_unlock(&lock);
                continue;
            }
            l.epoch = epoch;
            memcpy(l.config, codec, codec_size);
            l.config_size = (unsigned)codec_size;
            pthread_mutex_unlock(&lock);
            if (link_open(&l) != 0) retry_at = now_ms() + retry_ms;
            continue;
        }
        if (l.epoch != epoch) {
            pthread_mutex_unlock(&lock);
            link_close(&l, "new_stream_or_hold");
            retry_ms = TEE_RETRY_MS;
            retry_at = 0;
            continue;
        }
        n = next_au_locked(&l, &flags, &received_us);
        if (!n) wait_locked(100);
        pthread_mutex_unlock(&lock);

        if ((n && send_au(&l, n, flags, received_us) != 0) || link_read(&l, 0, NULL) != 0) {
            /* A renderer whose decoder cannot start ends every link: slow down. */
            retry_ms = l.was_ready ? TEE_RETRY_MS : retry_ms < 16000u ? retry_ms * 2u : retry_ms;
            retry_at = now_ms() + retry_ms;
            link_close(&l, "renderer");
            continue;
        }
        if (n) l.sent++;
    }
    return NULL;
}

int aa_tee_start(int port) {
    pthread_condattr_t ca;
    pthread_t t;
    /* Before the writer exists and before any frame: nothing uses the condition yet. */
    if (pthread_condattr_init(&ca) == 0) {
        if (pthread_condattr_setclock(&ca, CLOCK_MONOTONIC) == 0 && pthread_cond_destroy(&more) == 0) {
            if (pthread_cond_init(&more, &ca) == 0)
                tee_clock = CLOCK_MONOTONIC;
            else
                pthread_cond_init(&more, NULL);
        }
        pthread_condattr_destroy(&ca);
    }
    if (port <= 0 || port > 65535) return -1;
    tee_port = port;
    if (pthread_create(&t, NULL, writer, NULL) != 0) {
        tee_port = 0;
        return -1;
    }
    pthread_detach(t);
    return 0;
}
