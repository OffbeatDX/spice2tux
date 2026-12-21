// Generalized native PipeWire audio bridge for Spice2x under Wine.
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

// The Python host validates the live stream by reading callbacks and request.
_Static_assert(offsetof(struct pcm_ring, callbacks) == 76 &&
               offsetof(struct pcm_ring, request) == 80,
               "pcm_ring header layout changed");

struct playback {
    struct pw_main_loop *loop;
    struct pw_stream *stream;
    struct pcm_ring *ring;
    bool started;
    bool ready;
    bool measure_delay;
    double delay_sum;
    unsigned delay_count;
};

static void measure_output_delay(struct playback *p) {
    struct pcm_ring *r = p->ring;
    if (pcm_load(&r->callbacks) < 8u) {
        return;
    }
    if (pcm_load(&r->running) != 0u || pcm_load(&r->callbacks) >= 128u) {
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
    out->chunk->offset = 0;
    out->chunk->stride = stride;
    out->chunk->size = n * stride;
    b->size = n;
    pw_stream_queue_buffer(p->stream, b);
}

static void on_state_changed(void *data, enum pw_stream_state old,
                             enum pw_stream_state state, const char *error) {
    (void)old;
    struct playback *p = data;
    if (state == PW_STREAM_STATE_STREAMING && !p->ready) {
        p->ready = true;
        pcm_store(&p->ring->magic, PCM_MAGIC);
        puts("ready");
        fflush(stdout);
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

static const struct pw_stream_events stream_events = {
    PW_VERSION_STREAM_EVENTS,
    .state_changed = on_state_changed,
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
        "  --block N            Producer block size (32..1024 power of 2, default 64)\n"
        "  --rate HZ            Stream sample rate (44100 or 48000, default 44100)\n"
        "  --latency-rate HZ    Denominator for node.latency (default 48000)\n"
        "  --name NAME          PipeWire node name (default spice2x.audio)\n"
        "  --label LABEL        Human-readable stream label (default Spice2x)\n"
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
    const char *label = "Spice2x";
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
    r->reserve = PCM_DEFAULT_RESERVE;

    pw_init(NULL, NULL);
    struct playback p = {
        .loop = pw_main_loop_new(NULL),
        .ring = r,
        .measure_delay = measure_delay,
    };
    if (!p.loop) {
        munmap(r, sizeof(*r));
        pw_deinit();
        return 1;
    }

    struct pw_loop *loop = pw_main_loop_get_loop(p.loop);
    pw_loop_add_signal(loop, SIGINT, on_signal, p.loop);
    pw_loop_add_signal(loop, SIGTERM, on_signal, p.loop);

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

    pw_stream_destroy(p.stream);
    pw_main_loop_destroy(p.loop);
    pw_deinit();
    fprintf(stderr, "spice2tux-pipewire: %u callbacks, %u peak request, %u underruns (%u frames missing)\n",
            pcm_load(&r->callbacks), pcm_load(&r->peak_request),
            pcm_load(&r->underruns), pcm_load(&r->missing));
    munmap(r, sizeof(*r));
    return p.ready ? 0 : 1;
}
