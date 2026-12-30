// Generalized native PipeWire audio bridge for spice2x under Wine.
//
// Consumes 32-bit stereo PCM from a shared memory ring mapped into Wine and
// feeds PipeWire on its RT audio clock. Works for any game profile, sample
// rate (44100 or 48000 Hz), and buffer size (16..1024 frames).
#define _GNU_SOURCE
#include <pipewire/pipewire.h>
#include <spa/param/audio/format-utils.h>

#include <getopt.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <unistd.h>

#include "pcm_ring.h"
#include "priority.h"
#include "usb_queue.h"

// The Python host validates the live stream by reading callbacks and request.
_Static_assert(offsetof(struct pcm_ring, callbacks) == 76 &&
               offsetof(struct pcm_ring, request) == 80,
               "pcm_ring header layout changed");

struct playback {
    struct pw_main_loop *loop;
    struct pw_stream *stream;
    struct pcm_ring *ring;
    struct usb_queue usb;
    struct spa_source *timeout;
    struct priority priority;
    struct spa_source *priority_request;
    unsigned long busy_ticks;
    struct spa_source *cycling;  // Signalled once the graph runs at the speed the stream asked for.
    struct spa_io_position *position;
    uint32_t duration, graph_rate;
    uint32_t quantum, latency_rate;
    uint32_t priority_requests;
    bool started;
    bool streaming;
    bool ready;
    bool measure_delay;
    int last_sync;
    uint32_t settled;  // Callbacks before the card ran the way it will stay, plus one.
    double delay_sum;
    unsigned delay_count;
};

static void measure_output_delay(struct playback *p) {
    struct pcm_ring *r = p->ring;
    const uint32_t settled = pcm_load(&p->settled);
    const uint32_t callbacks = pcm_load(&r->callbacks) + 1u - settled;
    if (!settled || callbacks < 8u) {
        return;
    }
    if (pcm_load(&r->running) != 0u || callbacks >= 128u) {
        p->measure_delay = false;
        return;
    }
    struct pw_time t = {0};
    if (pw_stream_get_time_n(p->stream, &t, sizeof(t)) < 0 ||
            !t.rate.denom || !t.rate.num || t.delay < 0) {
        return;
    }
    const double frames = (double)t.delay * t.rate.num * r->rate / t.rate.denom
                        + t.buffered + t.queued;
    if (frames > r->rate) {
        return;
    }
    p->delay_sum += frames;
    if (++p->delay_count == 32u) {
        pcm_store(&r->output_delay, (uint32_t)(p->delay_sum / p->delay_count + 0.5));
        p->measure_delay = false;
    }
}

static void on_process(void *data) {
    struct playback *p = data;
    struct pw_buffer *b = pw_stream_dequeue_buffer(p->stream);
    if (!b) {
        return;
    }
    struct spa_data *out = &b->buffer->datas[0];
    struct pcm_ring *r = p->ring;
    const uint32_t stride = sizeof(struct stereo_frame);
    const uint32_t max_frames = out->maxsize / stride;
    const uint32_t n = b->requested > 0 ? SPA_MIN(b->requested, max_frames) : max_frames;

    if (!out->data || !n) {
        b->size = 0;
        out->chunk->size = 0;
        pw_stream_queue_buffer(p->stream, b);
        return;
    }
    if (p->measure_delay) {
        measure_output_delay(p);
    }
    pcm_pull(r, &p->started, out->data, n);
    if (pcm_load(&r->callbacks) == 8u && p->position) {
        pcm_store(&p->graph_rate, p->position->clock.rate.denom);
        pcm_store(&p->duration, (uint32_t)p->position->clock.duration);
        pw_loop_signal_event(pw_main_loop_get_loop(p->loop), p->cycling);
    }
    const uint32_t requests = pcm_load(&r->priority_requests);
    if (requests != p->priority_requests) {
        p->priority_requests = requests;
        pw_loop_signal_event(pw_main_loop_get_loop(p->loop), p->priority_request);
    }
    out->chunk->offset = 0;
    out->chunk->stride = stride;
    out->chunk->size = n * stride;
    b->size = n;
    pw_stream_queue_buffer(p->stream, b);
}

static void on_settled(void *data) {
    struct playback *p = data;
    if (p->ready) {
        return;
    }
    p->ready = true;
    pcm_store(&p->settled, pcm_load(&p->ring->callbacks) + 1u);
    pcm_store(&p->ring->magic, PCM_MAGIC);
    puts("ready");
    fflush(stdout);
}

static void on_timeout(void *data, uint64_t expirations) {
    (void)expirations;
    struct playback *p = data;
    usb_queue_timeout(&p->usb);
    on_settled(p);
}

static void on_io_changed(void *data, uint32_t id, void *area, uint32_t size) {
    struct playback *p = data;
    if (id == SPA_IO_Position) {
        p->position = size >= sizeof(*p->position) ? area : NULL;
    }
}

static void on_cycling(void *data, uint64_t count) {
    (void)count;
    struct playback *p = data;
    if (p->usb.registry) {
        return;
    }
    p->usb.cycle = usb_queue_cycle(p->quantum, p->latency_rate, pcm_load(&p->duration), pcm_load(&p->graph_rate));
    if (!usb_queue_start(&p->usb, pw_stream_get_core(p->stream), pw_stream_get_node_id(p->stream))) {
        on_settled(p);
    }
}

static void on_priority_request(void *data, uint64_t count) {
    (void)count;
    struct playback *p = data;
    priority_find(&p->priority);
    const unsigned realtime = priority_raise(&p->priority);
    fprintf(stderr, "spice2tux-pipewire: %u of %u sound threads run in real time\n", realtime, p->priority.count);
}

static void on_priority_check(void *data, uint64_t expirations) {
    (void)expirations;
    struct playback *p = data;
    if (priority_check(&p->priority, p->busy_ticks)) {
        fprintf(stderr, "spice2tux-pipewire: the sound %s\n",
                p->priority.raised ? "threads run in real time again" : "threads keep a CPU busy, so they run at a normal priority");
    }
}

static void on_state_changed(void *data, enum pw_stream_state old,
                             enum pw_stream_state state, const char *error) {
    (void)old;
    struct playback *p = data;
    if (state == PW_STREAM_STATE_STREAMING && !p->streaming) {
        p->streaming = true;
        // Don't hold up the game for a card that doesn't answer.
        struct timespec wait = { .tv_sec = 1 };
        pw_loop_update_timer(pw_main_loop_get_loop(p->loop), p->timeout, &wait, NULL, false);
    }
    if (state == PW_STREAM_STATE_ERROR) {
        fprintf(stderr, "spice2tux-pipewire: %s\n", error ? error : "stream error");
        pw_main_loop_quit(p->loop);
    }
}

static void on_signal(void *data, int signal_number) {
    (void)signal_number;
    pw_main_loop_quit(data);
}

static void on_finished(void *data, uint32_t id, int seq) {
    struct playback *p = data;
    if (id == PW_ID_CORE && seq == p->last_sync) {
        pw_main_loop_quit(p->loop);
    }
}

static void on_finish_timeout(void *data, uint64_t expirations) {
    (void)expirations;
    pw_main_loop_quit(data);
}

// Wait until the server has handled everything sent so far, for up to half a second.
static void finish_requests(struct playback *p) {
    static const struct pw_core_events events = {
        PW_VERSION_CORE_EVENTS,
        .done = on_finished,
    };
    struct spa_hook listener;
    struct pw_core *core = pw_stream_get_core(p->stream);
    struct pw_loop *loop = pw_main_loop_get_loop(p->loop);
    struct spa_source *timer = pw_loop_add_timer(loop, on_finish_timeout, p->loop);
    struct timespec wait = { .tv_nsec = 500000000 };
    pw_loop_update_timer(loop, timer, &wait, NULL, false);
    pw_core_add_listener(core, &listener, &events, p);
    p->last_sync = pw_core_sync(core, PW_ID_CORE, 0);
    pw_main_loop_run(p->loop);
    spa_hook_remove(&listener);
    pw_loop_destroy_source(loop, timer);
}

static const struct pw_stream_events stream_events = {
    PW_VERSION_STREAM_EVENTS,
    .state_changed = on_state_changed,
    .io_changed = on_io_changed,
    .process = on_process,
};

static uint32_t parse_u32(const char *text) {
    if (!text || !*text) {
        return 0;
    }
    char *end = NULL;
    unsigned long n = strtoul(text, &end, 10);
    return (!*end && n <= UINT32_MAX) ? (uint32_t)n : 0;
}

static void usage(void) {
    fputs(
        "Usage: spice2tux-pipewire --fd FD [options]\n"
        "  --fd FD              Inherited ring buffer file descriptor (>= 3)\n"
        "  --quantum N          PipeWire quantum request (16..1024 power of 2, default 32)\n"
        "  --block N            Producer block size (16..1024 power of 2, default 64)\n"
        "  --rate HZ            Stream sample rate (44100 or 48000, default 44100)\n"
        "  --latency-rate HZ    Denominator for node.latency (default 48000)\n"
        "  --name NAME          PipeWire node name (default spice2x.audio)\n"
        "  --label LABEL        Human-readable stream label (default spice2x)\n"
        "  --measure-delay      Sample PipeWire downstream delay during preroll\n",
        stderr);
}

int main(int argc, char **argv) {
    int fd = -1;
    uint32_t quantum = 32u;
    uint32_t block = PCM_DEFAULT_BLOCK;
    uint32_t rate = PCM_DEFAULT_RATE;
    uint32_t latency_rate = 48000u;
    const char *node_name = "spice2x.audio";
    const char *label = "spice2x";
    bool measure_delay = false;

    static const struct option long_opts[] = {
        {"fd", required_argument, NULL, 'f'},
        {"quantum", required_argument, NULL, 'q'},
        {"block", required_argument, NULL, 'b'},
        {"rate", required_argument, NULL, 'r'},
        {"latency-rate", required_argument, NULL, 'L'},
        {"name", required_argument, NULL, 'n'},
        {"label", required_argument, NULL, 'l'},
        {"measure-delay", no_argument, NULL, 'm'},
        {"help", no_argument, NULL, 'h'},
        {NULL, 0, NULL, 0},
    };

    int opt;
    while ((opt = getopt_long(argc, argv, "f:q:b:r:L:n:l:mh", long_opts, NULL)) != -1) {
        switch (opt) {
            case 'f': fd = atoi(optarg); break;
            case 'q': quantum = parse_u32(optarg); break;
            case 'b': block = parse_u32(optarg); break;
            case 'r': rate = parse_u32(optarg); break;
            case 'L': latency_rate = parse_u32(optarg); break;
            case 'n': node_name = optarg; break;
            case 'l': label = optarg; break;
            case 'm': measure_delay = true; break;
            case 'h': usage(); return 0;
            default: usage(); return 2;
        }
    }

    if (fd < 3 || !pcm_quantum_valid(quantum) || !pcm_block_valid(block) ||
            !pcm_rate_valid(rate) || !pcm_rate_valid(latency_rate)) {
        usage();
        return 2;
    }
    if (prctl(PR_SET_PDEATHSIG, SIGTERM) < 0) {
        return 1;
    }

    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size < (off_t)sizeof(struct pcm_ring)) {
        fprintf(stderr, "spice2tux-pipewire: invalid ring file descriptor %d\n", fd);
        return 1;
    }

    struct pcm_ring *r = mmap(NULL, sizeof(*r), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (r == MAP_FAILED) {
        perror("spice2tux-pipewire: mmap");
        return 1;
    }

    memset(r, 0, sizeof(*r));
    r->rate = rate;
    r->quantum = quantum;
    r->block = block;
    r->reserve = pcm_reserve(block);
    r->thread_tag = (uint32_t)getpid() & 0xfffffu;

    pw_init(NULL, NULL);
    struct playback p = {
        .loop = pw_main_loop_new(NULL),
        .ring = r,
        .measure_delay = measure_delay,
        .usb = { .settled = on_settled, .data = &p },
        .quantum = quantum,
        .latency_rate = latency_rate,
        .busy_ticks = (unsigned long)sysconf(_SC_CLK_TCK) * PRIORITY_CHECK_MS / 1000u * 9u / 10u,
    };
    if (!p.loop) {
        munmap(r, sizeof(*r));
        pw_deinit();
        return 1;
    }

    snprintf(p.priority.name, sizeof(p.priority.name), PCM_THREAD_NAME, r->thread_tag);
    struct pw_loop *loop = pw_main_loop_get_loop(p.loop);
    pw_loop_add_signal(loop, SIGINT, on_signal, p.loop);
    pw_loop_add_signal(loop, SIGTERM, on_signal, p.loop);
    p.timeout = pw_loop_add_timer(loop, on_timeout, &p);
    p.cycling = pw_loop_add_event(loop, on_cycling, &p);
    p.priority_request = pw_loop_add_event(loop, on_priority_request, &p);
    struct spa_source *check = pw_loop_add_timer(loop, on_priority_check, &p);
    struct timespec interval = { .tv_nsec = PRIORITY_CHECK_MS * 1000000L };
    pw_loop_update_timer(loop, check, &interval, &interval, false);

    char latency[32];
    snprintf(latency, sizeof(latency), "%u/%u", quantum, latency_rate);
    p.stream = pw_stream_new_simple(
        loop,
        label,
        pw_properties_new(
            PW_KEY_MEDIA_TYPE, "Audio",
            PW_KEY_MEDIA_CATEGORY, "Playback",
            PW_KEY_MEDIA_ROLE, "Game",
            PW_KEY_NODE_NAME, node_name,
            PW_KEY_NODE_LATENCY, latency,
            NULL),
        &stream_events,
        &p);
    if (!p.stream) {
        pw_main_loop_destroy(p.loop);
        munmap(r, sizeof(*r));
        pw_deinit();
        return 1;
    }

    uint8_t bytes[1024];
    struct spa_pod_builder builder = SPA_POD_BUILDER_INIT(bytes, sizeof(bytes));
    struct spa_audio_info_raw config = {
        .format = SPA_AUDIO_FORMAT_S32_LE,
        .rate = r->rate,
        .channels = 2,
        .position = { SPA_AUDIO_CHANNEL_FL, SPA_AUDIO_CHANNEL_FR },
    };
    const struct spa_pod *format = spa_format_audio_raw_build(&builder, SPA_PARAM_EnumFormat, &config);
    if (pw_stream_connect(
            p.stream,
            PW_DIRECTION_OUTPUT,
            PW_ID_ANY,
            PW_STREAM_FLAG_AUTOCONNECT | PW_STREAM_FLAG_MAP_BUFFERS | PW_STREAM_FLAG_RT_PROCESS,
            &format,
            1) < 0) {
        pw_stream_destroy(p.stream);
        pw_main_loop_destroy(p.loop);
        munmap(r, sizeof(*r));
        pw_deinit();
        return 1;
    }

    pw_main_loop_run(p.loop);

    priority_lower(&p.priority);
    pw_stream_set_active(p.stream, false);
    if (usb_queue_stop(&p.usb)) {
        finish_requests(&p);
    }
    pw_stream_destroy(p.stream);
    pw_main_loop_destroy(p.loop);
    pw_deinit();
    fprintf(stderr, "spice2tux-pipewire: %u callbacks, %u peak request, %u underruns (%u frames missing)\n",
            pcm_load(&r->callbacks), pcm_load(&r->peak_request),
            pcm_load(&r->underruns), pcm_load(&r->missing));
    munmap(r, sizeof(*r));
    return p.ready ? 0 : 1;
}
