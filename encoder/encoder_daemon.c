// H.264 on the graphics card for Play Video. Wine programs can't reach NVENC or VA-API, so this runs outside Wine.
//
// It uses the GPU that draws the game when it can: NVENC on NVIDIA, and VA-API on AMD and Intel. On AMD, VA-API
// drives the same video hardware as AMF. If nothing works, the DLL encodes with x264 instead.
#define _GNU_SOURCE
#include "protocol.h"

#include <arpa/inet.h>
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <unistd.h>

#include <libavcodec/avcodec.h>
#include <libavutil/hwcontext.h>
#include <libavutil/opt.h>
#include <libswscale/swscale.h>

enum { VENDOR_NVIDIA = 0x10de, MAX_GPUS = 16 };

struct gpu {
    unsigned vendor, device, domain, bus, slot, function;
    char node[64];  // /dev/dri/renderD*, or empty
};

struct encoder {
    AVCodecContext *codec;
    AVBufferRef *device;
    AVBufferRef *frames;
    struct SwsContext *convert;
    AVFrame *input;
    AVPacket *packet;
    int64_t pts;
    char name[64];
};

static struct enc_file_header *shared;
static pthread_mutex_t session_lock = PTHREAD_MUTEX_INITIALIZER;
static bool session_used[ENC_SESSIONS];

static unsigned read_hex(const char *dir, const char *name) {
    char path[320];
    unsigned value = 0;
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    FILE *file = fopen(path, "re");
    if (file) {
        if (fscanf(file, "%x", &value) != 1) value = 0;
        fclose(file);
    }
    return value;
}

static int find_gpus(struct gpu *out) {
    const char *root = "/sys/bus/pci/devices";
    DIR *devices = opendir(root);
    int count = 0;
    if (!devices) return 0;
    for (struct dirent *entry; count < MAX_GPUS && (entry = readdir(devices));) {
        struct gpu gpu = {0};
        char dir[300], drm[310];
        if (sscanf(entry->d_name, "%x:%x:%x.%x", &gpu.domain, &gpu.bus, &gpu.slot, &gpu.function) != 4) continue;
        snprintf(dir, sizeof(dir), "%s/%s", root, entry->d_name);
        if (read_hex(dir, "class") >> 16 != 0x03) continue;
        gpu.vendor = read_hex(dir, "vendor");
        gpu.device = read_hex(dir, "device");
        snprintf(drm, sizeof(drm), "%s/drm", dir);
        DIR *nodes = opendir(drm);
        if (nodes) {
            for (struct dirent *node; (node = readdir(nodes));)
                if (!strncmp(node->d_name, "renderD", 7))
                    snprintf(gpu.node, sizeof(gpu.node), "/dev/dri/%.40s", node->d_name);
            closedir(nodes);
        }
        out[count++] = gpu;
    }
    closedir(devices);
    return count;
}

static int match(const struct gpu *gpu, const struct enc_gpu *game) {
    if (game->has_pci)
        return gpu->domain == game->domain && gpu->bus == game->bus && gpu->slot == game->slot &&
               gpu->function == game->function ? 3 : 0;
    if (!game->vendor || gpu->vendor != game->vendor) return 0;
    return gpu->device == game->device ? 2 : 1;
}

// NVENC takes CUDA's own device number.
static int cuda_ordinal(const struct gpu *gpu) {
    void *lib = dlopen("libcuda.so.1", RTLD_NOW | RTLD_LOCAL);
    if (!lib) return -1;
    int (*init)(unsigned) = NULL, (*by_bus)(int *, const char *) = NULL;
    *(void **)&init = dlsym(lib, "cuInit");
    *(void **)&by_bus = dlsym(lib, "cuDeviceGetByPCIBusId");
    char id[32];
    int ordinal = -1;
    snprintf(id, sizeof(id), "%04x:%02x:%02x.%x", gpu->domain, gpu->bus, gpu->slot, gpu->function);
    if (!init || !by_bus || init(0) || by_bus(&ordinal, id)) ordinal = -1;
    return ordinal;  // The library stays loaded for NVENC.
}

static void encoder_close(struct encoder *e) {
    av_packet_free(&e->packet);
    sws_freeContext(e->convert);
    av_frame_free(&e->input);
    avcodec_free_context(&e->codec);
    av_buffer_unref(&e->frames);
    av_buffer_unref(&e->device);
    memset(e, 0, sizeof(*e));
}

static bool open_codec(struct encoder *e, const struct enc_open *want, const struct gpu *gpu, bool fallback) {
    const bool nvidia = gpu->vendor == VENDOR_NVIDIA;
    const AVCodec *codec = avcodec_find_encoder_by_name(nvidia ? "h264_nvenc" : "h264_vaapi");
    AVDictionary *options = NULL;
    AVCodecContext *c = e->codec = codec ? avcodec_alloc_context3(codec) : NULL;
    if (!c) return false;
    c->width = (int)want->width;
    c->height = (int)want->height;
    c->framerate = (AVRational){(int)want->fps_num, (int)want->fps_den};
    c->time_base = av_inv_q(c->framerate);
    c->gop_size = (int)want->gop;
    c->max_b_frames = 0;
    c->color_range = AVCOL_RANGE_MPEG;
    c->i_quant_factor = 1;
    c->i_quant_offset = (float)want->qp_i - (float)want->qp_p;
    av_dict_set_int(&options, "qp", want->qp_p, 0);
    if (nvidia) {
        const int ordinal = cuda_ordinal(gpu);
        if (ordinal < 0) goto fail;
        c->pix_fmt = AV_PIX_FMT_NV12;
        av_dict_set_int(&options, "gpu", ordinal, 0);
        av_dict_set(&options, "preset", "p4", 0);
        av_dict_set(&options, "tune", fallback ? "ll" : "hq", 0);
        av_dict_set(&options, "profile", want->profile == 66 ? "baseline" : want->profile == 77 ? "main" : "high", 0);
        av_dict_set(&options, "rc", "constqp", 0);
        av_dict_set(&options, "zerolatency", "1", 0);
        av_dict_set(&options, "delay", "0", 0);
        av_dict_set(&options, "forced-idr", "1", 0);
    } else {
        if (av_hwdevice_ctx_create(&e->device, AV_HWDEVICE_TYPE_VAAPI, gpu->node, NULL, 0) < 0 ||
                !(e->frames = av_hwframe_ctx_alloc(e->device)))
            goto fail;
        AVHWFramesContext *frames = (AVHWFramesContext *)e->frames->data;
        frames->format = AV_PIX_FMT_VAAPI;
        frames->sw_format = AV_PIX_FMT_NV12;
        frames->width = c->width;
        frames->height = c->height;
        frames->initial_pool_size = 4;
        if (av_hwframe_ctx_init(e->frames) < 0 || !(c->hw_frames_ctx = av_buffer_ref(e->frames))) goto fail;
        c->pix_fmt = AV_PIX_FMT_VAAPI;
        av_dict_set(&options, "rc_mode", "CQP", 0);
        // One frame in, one frame out. The game expects this.
        av_dict_set(&options, "async_depth", "1", 0);
        av_dict_set(&options, "low_power", fallback ? "1" : "0", 0);
        av_dict_set(&options, "profile",
                    want->profile == 66 ? "constrained_baseline" : want->profile == 77 ? "main" : "high", 0);
    }
    const int result = avcodec_open2(c, codec, &options);
    av_dict_free(&options);
    if (result < 0) return false;
    e->convert = sws_getContext(c->width, c->height, AV_PIX_FMT_BGRA, c->width, c->height, AV_PIX_FMT_NV12,
                                SWS_FAST_BILINEAR, NULL, NULL, NULL);
    return e->convert && (e->input = av_frame_alloc()) && (e->packet = av_packet_alloc());
fail:
    av_dict_free(&options);
    return false;
}

// Leaves one packet in e->packet. `pixels` is BGRA without padding.
static bool encode(struct encoder *e, const uint8_t *pixels, bool idr) {
    AVCodecContext *c = e->codec;
    AVFrame *surface = NULL, *input = e->input;
    av_packet_unref(e->packet);
    if (!input->data[0]) {
        input->format = AV_PIX_FMT_NV12;
        input->width = c->width;
        input->height = c->height;
    }
    if (input->data[0] ? av_frame_make_writable(input) < 0 : av_frame_get_buffer(input, 0) < 0) return false;
    if (sws_scale(e->convert, (const uint8_t *const[]){pixels}, (const int[]){c->width * 4}, 0, c->height,
                  input->data, input->linesize) != c->height)
        return false;
    if (e->frames) {
        surface = av_frame_alloc();
        if (!surface || av_hwframe_get_buffer(e->frames, surface, 0) < 0 ||
                av_hwframe_transfer_data(surface, input, 0) < 0) {
            av_frame_free(&surface);
            return false;
        }
        input = surface;
    }
    input->pts = e->pts++;
    input->color_range = AVCOL_RANGE_MPEG;
    input->pict_type = idr ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
    int result = avcodec_send_frame(c, input);
    av_frame_free(&surface);
    if (result >= 0) result = avcodec_receive_packet(c, e->packet);
    return result >= 0 && e->packet->size > 0 && e->packet->size <= (int)ENC_MAX_PACKET;
}

// Copies the SPS and PPS out of an Annex B packet.
static uint32_t copy_headers(const uint8_t *data, size_t size, uint8_t *out, size_t capacity) {
    size_t used = 0, start = 0;
    unsigned found = 0;
    for (size_t i = 0; i + 3 <= size + 3; ++i) {
        const bool end = i >= size;
        if (!end && !(i + 3 <= size && !data[i] && !data[i + 1] && data[i + 2] == 1)) continue;
        if (start) {
            size_t stop = end ? size : i;
            while (!end && stop > start && !data[stop - 1]) --stop;
            const unsigned type = data[start] & 31;
            if ((type == 7 || type == 8) && !(found & 1u << type)) {
                if (used + 4 + stop - start > capacity) return 0;
                memcpy(out + used, "\0\0\0\1", 4);
                memcpy(out + used + 4, data + start, stop - start);
                used += 4 + stop - start;
                found |= 1u << type;
            }
        }
        if (end || i + 3 >= size) break;
        start = i + 3;
        i += 2;
    }
    return found == (1u << 7 | 1u << 8) ? (uint32_t)used : 0;
}

// Drivers can open an encoder that then fails, so encode a black frame before promising anything. Its headers are
// also the real ones: some drivers change what FFmpeg asked for.
static uint32_t encoder_start(struct encoder *e, const struct enc_open *want, const struct gpu *gpu,
                              uint8_t *pixels, uint8_t *headers, size_t capacity) {
    const bool nvidia = gpu->vendor == VENDOR_NVIDIA;
    if (!nvidia && !gpu->node[0]) return 0;
    // Some Intel graphics only have the low-power encoder. On NVIDIA, "hq" is what the game and spice2x ask for,
    // but "ll" is sure to return each frame right away.
    for (int fallback = 0; fallback < 2; ++fallback) {
        memset(pixels, 0, (size_t)want->width * want->height * 4);
        if (open_codec(e, want, gpu, fallback) && encode(e, pixels, true)) {
            const uint32_t size = copy_headers(e->packet->data, (size_t)e->packet->size, headers, capacity);
            if (size) {
                snprintf(e->name, sizeof(e->name), "%s on GPU %04x:%02x:%02x.%x", nvidia ? "NVENC" : "VA-API",
                         gpu->domain, gpu->bus, gpu->slot, gpu->function);
                return size;
            }
        }
        encoder_close(e);
    }
    return 0;
}

static uint32_t choose_encoder(struct encoder *e, const struct enc_open *want, uint8_t *pixels,
                               uint8_t *headers, size_t capacity) {
    struct gpu gpus[MAX_GPUS];
    const int count = find_gpus(gpus);
    // The game's own GPU first, then any other that can help.
    for (int rank = 3; rank >= 0; --rank) {
        for (int i = 0; i < count; ++i) {
            if (match(&gpus[i], &want->gpu) != rank) continue;
            const uint32_t size = encoder_start(e, want, &gpus[i], pixels, headers, capacity);
            if (size) return size;
            fprintf(stderr, "Encoder: GPU %04x:%02x:%02x.%x can't encode H.264\n",
                    gpus[i].domain, gpus[i].bus, gpus[i].slot, gpus[i].function);
        }
    }
    return 0;
}

static bool receive(int fd, void *data, size_t size) {
    for (uint8_t *p = data; size;) {
        const ssize_t n = recv(fd, p, size, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return false;
        p += n;
        size -= (size_t)n;
    }
    return true;
}

static bool transmit(int fd, const void *data, size_t size, int flags) {
    for (const uint8_t *p = data; size;) {
        const ssize_t n = send(fd, p, size, MSG_NOSIGNAL | flags);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return false;
        p += n;
        size -= (size_t)n;
    }
    return true;
}

static bool valid(const struct enc_open *o) {
    uint8_t difference = 0;
    for (size_t i = 0; i < sizeof(o->token); ++i) difference |= o->token[i] ^ shared->token[i];
    return !difference && o->magic == ENC_MAGIC && o->version == ENC_VERSION &&
           o->width && o->height && !((o->width | o->height) & 1) &&
           o->width <= ENC_MAX_SIDE && o->height <= ENC_MAX_SIDE &&
           o->fps_num && o->fps_den && o->fps_num <= 1000000 && o->fps_den <= 100000 &&
           o->fps_num / o->fps_den <= 240 &&
           o->qp_p >= 1 && o->qp_p <= 51 && o->qp_i >= 1 && o->qp_i <= 51 && o->gop && o->gop <= 100000 &&
           (o->profile == 66 || o->profile == 77 || o->profile == 100);
}

static void serve(int fd, unsigned session, const struct enc_open *want) {
    uint8_t *region = (uint8_t *)shared + ENC_HEADER_BYTES + (size_t)session * ENC_REGION_BYTES;
    uint8_t headers[4096];
    struct encoder e = {0};
    struct enc_opened opened = {.session = session};
    opened.headers = choose_encoder(&e, want, region, headers, sizeof(headers));
    opened.ok = opened.headers != 0;
    memcpy(opened.name, e.name, sizeof(opened.name));
    if (!transmit(fd, &opened, sizeof(opened), opened.ok ? MSG_MORE : 0) ||
            !transmit(fd, headers, opened.headers, 0) || !opened.ok)
        goto done;

    const size_t frame_bytes = (size_t)want->width * want->height * 4;
    bool first = true;
    for (struct enc_frame frame; receive(fd, &frame, sizeof(frame)) && frame.slot < ENC_SLOTS;) {
        struct enc_packet reply = {0};
        // The slots are packed, so a small video doesn't spread over the whole region.
        if (encode(&e, region + frame.slot * frame_bytes, first || frame.force_idr)) {
            reply.bytes = (uint32_t)e.packet->size;
            reply.idr = (e.packet->flags & AV_PKT_FLAG_KEY) != 0;
        }
        // The game reads the headers from the first frame, and NVENC can leave them out.
        uint8_t scratch[4096];
        const bool add = reply.idr && !copy_headers(e.packet->data, reply.bytes, scratch, sizeof(scratch));
        const uint32_t body = reply.bytes;
        if (add) reply.bytes += opened.headers;
        first = first && !body;
        if (!transmit(fd, &reply, sizeof(reply), body ? MSG_MORE : 0) ||
                (add && !transmit(fd, headers, opened.headers, MSG_MORE)) ||
                (body && !transmit(fd, e.packet->data, body, 0)) || !body)
            break;
    }
done:
    encoder_close(&e);
}

static void *client(void *argument) {
    const int fd = (int)(intptr_t)argument;
    const int one = 1;
    struct timeval timeout = {.tv_sec = 5};
    struct enc_open want;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    if (receive(fd, &want, sizeof(want)) && valid(&want)) {
        // The game can pause between frames for as long as it likes.
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &(struct timeval){0}, sizeof(timeout));
        unsigned session = 0;
        pthread_mutex_lock(&session_lock);
        while (session < ENC_SESSIONS && session_used[session]) ++session;
        if (session < ENC_SESSIONS) session_used[session] = true;
        pthread_mutex_unlock(&session_lock);
        if (session < ENC_SESSIONS) {
            serve(fd, session, &want);
            pthread_mutex_lock(&session_lock);
            session_used[session] = false;
            pthread_mutex_unlock(&session_lock);
        } else {
            const struct enc_opened busy = {0};
            transmit(fd, &busy, sizeof(busy), 0);
        }
    }
    close(fd);
    return NULL;
}

int main(int argc, char **argv) {
    if (argc != 3 || strcmp(argv[1], "--fd")) {
        fprintf(stderr, "Usage: %s --fd N\nSpice2Tux starts this for IIDX Play Video.\n", argv[0]);
        return 2;
    }
    prctl(PR_SET_PDEATHSIG, SIGTERM);
    av_log_set_level(AV_LOG_ERROR);
    const int file = atoi(argv[2]);
    if (ftruncate(file, (off_t)ENC_FILE_BYTES)) {
        perror("Encoder: frame file");
        return 1;
    }
    shared = mmap(NULL, ENC_FILE_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, file, 0);
    if (shared == MAP_FAILED) {
        perror("Encoder: frame file");
        return 1;
    }

    struct sockaddr_in address = {.sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    socklen_t length = sizeof(address);
    const int server = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (server < 0 || bind(server, (struct sockaddr *)&address, length) || listen(server, ENC_SESSIONS) ||
            getsockname(server, (struct sockaddr *)&address, &length) ||
            getrandom(shared->token, sizeof(shared->token), 0) != (ssize_t)sizeof(shared->token)) {
        perror("Encoder: socket");
        return 1;
    }
    shared->magic = ENC_MAGIC;
    shared->version = ENC_VERSION;
    shared->port = ntohs(address.sin_port);
    puts("ready");
    fflush(stdout);

    for (;;) {
        const int fd = accept4(server, NULL, NULL, SOCK_CLOEXEC);
        if (fd < 0) {
            if (errno == EINTR || errno == ECONNABORTED) continue;
            perror("Encoder: accept");
            return 1;
        }
        pthread_t thread;
        if (pthread_create(&thread, NULL, client, (void *)(intptr_t)fd)) close(fd);
        else pthread_detach(thread);
    }
}
