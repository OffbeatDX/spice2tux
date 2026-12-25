// V4L2 webcam capture and MJPEG/YUV->BGRA decoding daemon for SpiceCamera.dll.
// Wine has no Media Foundation video capture backend, so this runs natively on Linux
// and shares decoded frames with SpiceCamera.dll through a mapped file + loopback TCP.
#define _GNU_SOURCE
#include "protocol.h"

#include <arpa/inet.h>
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/videodev2.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include <libavcodec/avcodec.h>
#include <libavutil/imgutils.h>
#include <libswscale/swscale.h>

enum { MAX_VIDEO_NODES = 64, V4L2_BUF_COUNT = 4 };

static struct cam_file_header *shared;
static pthread_mutex_t session_lock = PTHREAD_MUTEX_INITIALIZER;
static bool session_used[CAM_SESSIONS];

static int xioctl(int fd, unsigned long req, void *arg) {
    int r;
    do {
        r = ioctl(fd, req, arg);
    } while (r == -1 && errno == EINTR);
    return r;
}

static bool read_all(int fd, void *buf, size_t len) {
    for (uint8_t *p = buf; len;) {
        ssize_t n = recv(fd, p, len, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return false;
        p += n;
        len -= (size_t)n;
    }
    return true;
}

static bool write_all(int fd, const void *buf, size_t len) {
    for (const uint8_t *p = buf; len;) {
        ssize_t n = send(fd, p, len, MSG_NOSIGNAL);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return false;
        p += n;
        len -= (size_t)n;
    }
    return true;
}

static int64_t now_100ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 10000000LL + (int64_t)ts.tv_nsec / 100LL;
}

static void trim_whitespace(char *s) {
    size_t len = strlen(s);
    while (len > 0 && isspace((unsigned char)s[len - 1])) s[--len] = '\0';
}

static bool read_sysfs_line(const char *path, char *out, size_t out_size) {
    FILE *f = fopen(path, "re");
    if (!f) return false;
    bool ok = fgets(out, (int)out_size, f) != NULL;
    fclose(f);
    if (ok) trim_whitespace(out);
    return ok && out[0] != '\0';
}

// Sanitize strings placed into the Windows-like symbolic link.
// spice2x uses the symlink inside a RapidJSON pointer path, so '/' and '~' must not appear.
static void sanitize_id_part(const char *src, char *dst, size_t dst_size) {
    size_t j = 0;
    for (size_t i = 0; src[i] && j + 1 < dst_size; i++) {
        unsigned char c = (unsigned char)src[i];
        if (isalnum(c) || c == '-' || c == '_' || c == '.') {
            dst[j++] = (char)tolower(c);
        } else {
            dst[j++] = '_';
        }
    }
    dst[j] = '\0';
}

static bool read_sysfs_attr(const char *dir, const char *name, char *out, size_t out_size) {
    char path[PATH_MAX];
    int n = snprintf(path, sizeof(path), "%s/%s", dir, name);
    return n > 0 && (size_t)n < sizeof(path) && read_sysfs_line(path, out, out_size);
}

// Some webcam models ship every unit with the same serial, and one webcam can have several capture
// nodes. With add_location, the USB port, interface and node index tell those apart.
static void build_symlink(int node_idx, const char *bus_info, bool add_location, char *out, size_t out_size) {
    char node_dir[64], dev_link[80];
    snprintf(node_dir, sizeof(node_dir), "/sys/class/video4linux/video%d", node_idx);
    snprintf(dev_link, sizeof(dev_link), "%s/device", node_dir);
    char vid[16] = "", pid[16] = "", serial[64] = "";

    // realpath needs PATH_MAX bytes, so let it allocate them.
    char *cur = realpath(dev_link, NULL);
    for (int depth = 0; cur && depth < 4; depth++) {
        if (read_sysfs_attr(cur, "idVendor", vid, sizeof(vid)) &&
            read_sysfs_attr(cur, "idProduct", pid, sizeof(pid))) {
            read_sysfs_attr(cur, "serial", serial, sizeof(serial));
            break;
        }
        char *slash = strrchr(cur, '/');
        if (!slash || slash == cur) break;
        *slash = '\0';
    }
    free(cur);

    char raw_id[128], id_part[128];
    if (serial[0]) {
        snprintf(raw_id, sizeof(raw_id), "%s", serial);
    } else if (bus_info[0]) {
        snprintf(raw_id, sizeof(raw_id), "%s", bus_info);
    } else {
        snprintf(raw_id, sizeof(raw_id), "video%d", node_idx);
    }
    if (add_location) {
        char index[8] = "0", interface[8] = "0";
        read_sysfs_attr(dev_link, "bInterfaceNumber", interface, sizeof(interface));
        read_sysfs_attr(node_dir, "index", index, sizeof(index));
        size_t used = strlen(raw_id);
        snprintf(raw_id + used, sizeof(raw_id) - used, "-%s-%s-%s", bus_info, interface, index);
    }
    sanitize_id_part(raw_id, id_part, sizeof(id_part));

    if (vid[0] && pid[0]) {
        char vid_clean[16], pid_clean[16];
        sanitize_id_part(vid, vid_clean, sizeof(vid_clean));
        sanitize_id_part(pid, pid_clean, sizeof(pid_clean));
        snprintf(out, out_size,
                 "\\\\?\\usb#vid_%s&pid_%s#%s#{e5323777-f976-4f5b-9b55-b94699c46e44}\\global",
                 vid_clean, pid_clean, id_part);
    } else {
        snprintf(out, out_size,
                 "\\\\?\\v4l2#video%d#%s#{e5323777-f976-4f5b-9b55-b94699c46e44}\\global",
                 node_idx, id_part);
    }
}

struct ctrl_mapping {
    uint32_t v4l2_id;
    uint32_t v4l2_auto_id;
    bool is_exposure_menu;
    bool scale_arcsec;
};

static const struct ctrl_mapping CTRL_MAP[CAM_CTRL_COUNT] = {
    [0] = {V4L2_CID_PAN_ABSOLUTE, 0, false, true},                                    // Pan
    [1] = {V4L2_CID_TILT_ABSOLUTE, 0, false, true},                                   // Tilt
    [2] = {V4L2_CID_ROTATE, 0, false, false},                                         // Roll
    [3] = {V4L2_CID_ZOOM_ABSOLUTE, 0, false, false},                                  // Zoom
    [4] = {V4L2_CID_EXPOSURE_ABSOLUTE, V4L2_CID_EXPOSURE_AUTO, true, false},          // Exposure
    [5] = {V4L2_CID_IRIS_ABSOLUTE, 0, false, false},                                  // Iris
    [6] = {V4L2_CID_FOCUS_ABSOLUTE, V4L2_CID_FOCUS_AUTO, false, false},               // Focus
};

static int32_t ctrl_scale_factor(const struct ctrl_mapping *m, const struct v4l2_queryctrl *q) {
    if (m->scale_arcsec && q->step >= 3600 && (q->step % 3600) == 0) return 3600;
    return 1;
}

// The menu entry that automates exposure time. Cameras have aperture priority, full auto, or neither.
static int auto_exposure_mode(int fd) {
    static const int modes[] = {V4L2_EXPOSURE_APERTURE_PRIORITY, V4L2_EXPOSURE_AUTO};
    for (size_t i = 0; i < sizeof(modes) / sizeof(modes[0]); i++) {
        struct v4l2_querymenu item = {.id = V4L2_CID_EXPOSURE_AUTO, .index = (uint32_t)modes[i]};
        if (xioctl(fd, VIDIOC_QUERYMENU, &item) == 0) return modes[i];
    }
    return -1;
}

static bool query_one_ctrl(int fd, uint32_t prop, struct cam_ctrl_info *out) {
    memset(out, 0, sizeof(*out));
    if (prop >= CAM_CTRL_COUNT) return false;
    const struct ctrl_mapping *m = &CTRL_MAP[prop];
    struct v4l2_queryctrl q = {.id = m->v4l2_id};
    if (xioctl(fd, VIDIOC_QUERYCTRL, &q) < 0 || (q.flags & V4L2_CTRL_FLAG_DISABLED)) return false;

    int32_t scale = ctrl_scale_factor(m, &q);
    out->min_val = q.minimum / scale;
    out->max_val = q.maximum / scale;
    out->step = q.step >= scale ? q.step / scale : 1;
    out->default_val = q.default_value / scale;
    out->caps_flags = CAM_CTRL_FLAG_MANUAL;
    out->value_flags = CAM_CTRL_FLAG_MANUAL;

    struct v4l2_control c = {.id = m->v4l2_id};
    if (xioctl(fd, VIDIOC_G_CTRL, &c) == 0) {
        out->value = c.value / scale;
    } else {
        out->value = out->default_val;
    }

    if (m->v4l2_auto_id) {
        struct v4l2_queryctrl qa = {.id = m->v4l2_auto_id};
        if (xioctl(fd, VIDIOC_QUERYCTRL, &qa) == 0 && !(qa.flags & V4L2_CTRL_FLAG_DISABLED) &&
            (!m->is_exposure_menu || auto_exposure_mode(fd) >= 0)) {
            out->caps_flags |= CAM_CTRL_FLAG_AUTO;
            struct v4l2_control ca = {.id = m->v4l2_auto_id};
            if (xioctl(fd, VIDIOC_G_CTRL, &ca) == 0) {
                bool is_auto = m->is_exposure_menu ? (ca.value == V4L2_EXPOSURE_AUTO ||
                                                      ca.value == V4L2_EXPOSURE_APERTURE_PRIORITY)
                                                   : (ca.value != 0);
                out->value_flags = is_auto ? CAM_CTRL_FLAG_AUTO : CAM_CTRL_FLAG_MANUAL;
            }
        }
    }
    return true;
}

static bool set_one_ctrl(int fd, uint32_t prop, int32_t value, uint32_t flags) {
    if (prop >= CAM_CTRL_COUNT) return false;
    const struct ctrl_mapping *m = &CTRL_MAP[prop];
    struct v4l2_queryctrl q = {.id = m->v4l2_id};
    if (xioctl(fd, VIDIOC_QUERYCTRL, &q) < 0 || (q.flags & V4L2_CTRL_FLAG_DISABLED)) return false;

    bool want_auto = (flags & CAM_CTRL_FLAG_AUTO) != 0;
    if (m->v4l2_auto_id) {
        struct v4l2_control ca = {.id = m->v4l2_auto_id};
        if (m->is_exposure_menu) {
            ca.value = want_auto ? auto_exposure_mode(fd) : V4L2_EXPOSURE_MANUAL;
            if (ca.value < 0) return false;
        } else {
            ca.value = want_auto ? 1 : 0;
        }
        if (xioctl(fd, VIDIOC_S_CTRL, &ca) < 0 && want_auto) return false;
        if (want_auto) return true;
    }

    int32_t scale = ctrl_scale_factor(m, &q);
    int64_t scaled = (int64_t)value * scale;
    if (scaled < q.minimum) scaled = q.minimum;
    if (scaled > q.maximum) scaled = q.maximum;
    struct v4l2_control c = {.id = m->v4l2_id, .value = (int32_t)scaled};
    return xioctl(fd, VIDIOC_S_CTRL, &c) == 0;
}

static int format_priority(uint32_t fmt) {
    // Prefer MJPG for USB 2.0 multi-cam bandwidth, then NV12, then YUYV.
    if (fmt == CAM_FMT_MJPG) return 3;
    if (fmt == CAM_FMT_NV12) return 2;
    return 1;
}

static uint32_t v4l2_to_cam_fmt(uint32_t pixfmt) {
    if (pixfmt == V4L2_PIX_FMT_MJPEG) return CAM_FMT_MJPG;
    if (pixfmt == V4L2_PIX_FMT_YUYV) return CAM_FMT_YUYV;
    if (pixfmt == V4L2_PIX_FMT_NV12) return CAM_FMT_NV12;
    return 0;
}

static uint32_t cam_to_v4l2_fmt(uint32_t fmt) {
    if (fmt == CAM_FMT_MJPG) return V4L2_PIX_FMT_MJPEG;
    if (fmt == CAM_FMT_NV12) return V4L2_PIX_FMT_NV12;
    return V4L2_PIX_FMT_YUYV;
}

static void add_mode_dedup(struct cam_mode_info *modes, uint32_t *count,
                           uint32_t w, uint32_t h, uint32_t fps_num, uint32_t fps_den, uint32_t fmt) {
    if (w < 160 || h < 90 || w > CAM_MAX_WIDTH || h > CAM_MAX_HEIGHT) return;
    if (fps_num == 0 || fps_den == 0) return;
    uint32_t fps_int = fps_num / fps_den;
    if (fps_int == 0 || fps_int > 240) return;

    for (uint32_t i = 0; i < *count; i++) {
        if (modes[i].width == w && modes[i].height == h &&
            (modes[i].fps_num / modes[i].fps_den) == fps_int) {
            if (format_priority(fmt) > format_priority(modes[i].format)) {
                modes[i].fps_num = fps_num;
                modes[i].fps_den = fps_den;
                modes[i].format = fmt;
            }
            return;
        }
    }
    if (*count < CAM_MAX_MODES) {
        modes[(*count)++] = (struct cam_mode_info){
            .width = w, .height = h, .fps_num = fps_num, .fps_den = fps_den, .format = fmt,
        };
    }
}

static void enum_intervals_for_size(int fd, uint32_t pixfmt, uint32_t cam_fmt, uint32_t w, uint32_t h,
                                    struct cam_mode_info *modes, uint32_t *count) {
    struct v4l2_frmivalenum ival = {.index = 0, .pixel_format = pixfmt, .width = w, .height = h};
    bool any = false;
    while (xioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, &ival) == 0) {
        if (ival.type == V4L2_FRMIVAL_TYPE_DISCRETE) {
            // V4L2 interval is seconds/frame; MF frame rate is frames/second (inverted).
            add_mode_dedup(modes, count, w, h, ival.discrete.denominator, ival.discrete.numerator, cam_fmt);
            any = true;
            ival.index++;
        } else {
            static const uint32_t std_fps[] = {60, 30, 24, 15};
            double min_fps = ival.stepwise.max.numerator
                                 ? (double)ival.stepwise.max.denominator / ival.stepwise.max.numerator
                                 : 1.0;
            double max_fps = ival.stepwise.min.numerator
                                 ? (double)ival.stepwise.min.denominator / ival.stepwise.min.numerator
                                 : 60.0;
            for (size_t k = 0; k < sizeof(std_fps) / sizeof(std_fps[0]); k++) {
                if ((double)std_fps[k] >= min_fps - 0.1 && (double)std_fps[k] <= max_fps + 0.1) {
                    add_mode_dedup(modes, count, w, h, std_fps[k], 1, cam_fmt);
                    any = true;
                }
            }
            break;
        }
    }
    if (!any) {
        add_mode_dedup(modes, count, w, h, 30, 1, cam_fmt);
    }
}

static uint32_t enum_device_modes(int fd, struct cam_mode_info *modes) {
    uint32_t count = 0;
    struct v4l2_fmtdesc fmt = {.index = 0, .type = V4L2_BUF_TYPE_VIDEO_CAPTURE};
    while (xioctl(fd, VIDIOC_ENUM_FMT, &fmt) == 0) {
        uint32_t cam_fmt = v4l2_to_cam_fmt(fmt.pixelformat);
        if (cam_fmt) {
            struct v4l2_frmsizeenum sz = {.index = 0, .pixel_format = fmt.pixelformat};
            while (xioctl(fd, VIDIOC_ENUM_FRAMESIZES, &sz) == 0) {
                if (sz.type == V4L2_FRMSIZE_TYPE_DISCRETE) {
                    enum_intervals_for_size(fd, fmt.pixelformat, cam_fmt,
                                            sz.discrete.width, sz.discrete.height, modes, &count);
                    sz.index++;
                } else {
                    static const uint32_t std_w[] = {1920, 1280, 960, 640};
                    static const uint32_t std_h[] = {1080, 720, 720, 480};
                    for (size_t k = 0; k < sizeof(std_w) / sizeof(std_w[0]); k++) {
                        if (std_w[k] >= sz.stepwise.min_width && std_w[k] <= sz.stepwise.max_width &&
                            std_h[k] >= sz.stepwise.min_height && std_h[k] <= sz.stepwise.max_height) {
                            enum_intervals_for_size(fd, fmt.pixelformat, cam_fmt,
                                                    std_w[k], std_h[k], modes, &count);
                        }
                    }
                    break;
                }
            }
        }
        fmt.index++;
    }
    return count;
}

static bool probe_device(int node_idx, struct cam_device_info *dev, char *bus_info, size_t bus_size,
                         struct cam_mode_info *modes) {
    char path[64];
    snprintf(path, sizeof(path), "/dev/video%d", node_idx);
    int fd = open(path, O_RDWR | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return false;

    struct v4l2_capability cap = {0};
    bool ok = false;
    if (xioctl(fd, VIDIOC_QUERYCAP, &cap) == 0) {
        uint32_t caps = (cap.capabilities & V4L2_CAP_DEVICE_CAPS) ? cap.device_caps : cap.capabilities;
        if ((caps & V4L2_CAP_VIDEO_CAPTURE) && (caps & V4L2_CAP_STREAMING)) {
            uint32_t n = enum_device_modes(fd, modes);
            if (n > 0) {
                memset(dev, 0, sizeof(*dev));
                snprintf(dev->dev_path, sizeof(dev->dev_path), "%s", path);
                snprintf(dev->friendly_name, sizeof(dev->friendly_name), "%s", (const char *)cap.card);
                trim_whitespace(dev->friendly_name);
                if (!dev->friendly_name[0]) snprintf(dev->friendly_name, sizeof(dev->friendly_name), "Camera %d", node_idx);
                snprintf(bus_info, bus_size, "%s", (const char *)cap.bus_info);
                build_symlink(node_idx, bus_info, false, dev->symlink, sizeof(dev->symlink));
                dev->mode_count = n;
                for (uint32_t p = 0; p < CAM_CTRL_COUNT; p++) {
                    query_one_ctrl(fd, p, &dev->controls[p]);
                }
                ok = true;
            }
        }
    }
    close(fd);
    return ok;
}

static bool is_valid_dev_path(const char *path) {
    if (strncmp(path, "/dev/video", 10) != 0 || !isdigit((unsigned char)path[10])) return false;
    for (const char *p = path + 10; *p; p++) {
        if (!isdigit((unsigned char)*p)) return false;
    }
    return true;
}

struct mmap_buf {
    void *data;
    size_t length;
};

struct capture_session {
    uint32_t slot_index;
    int v4l2_fd;
    char dev_path[64];
    uint8_t *shm_base;

    struct mmap_buf bufs[V4L2_BUF_COUNT];
    uint32_t buf_count;
    bool streaming;
    uint32_t width, height, v4l2_fmt, stride;
    uint32_t src_stride; // Bytes per row from the camera, which can include padding.

    AVCodecContext *mjpeg;
    AVFrame *decoded;
    AVPacket *pkt;
    struct SwsContext *sws;
    enum AVPixelFormat sws_fmt;
    int sws_w, sws_h;

    pthread_t thread;
    bool thread_running;
    pthread_mutex_t lock;
    pthread_cond_t cond;
    bool stop_thread;
    bool failed;
    uint32_t latest_slot;
    uint32_t client_slot;
    uint64_t frame_seq;
    int64_t frame_ts;
};

static bool decode_frame_to_bgra(struct capture_session *s, const uint8_t *src, size_t len, uint8_t *dst) {
    const uint8_t *planes[4] = {NULL};
    int strides[4] = {0};
    enum AVPixelFormat src_fmt = AV_PIX_FMT_NONE;
    int src_w = (int)s->width;
    int src_h = (int)s->height;

    if (s->v4l2_fmt == V4L2_PIX_FMT_MJPEG) {
        if (!s->mjpeg) return false;
        av_packet_unref(s->pkt);
        s->pkt->data = (uint8_t *)src;
        s->pkt->size = (int)len;
        if (avcodec_send_packet(s->mjpeg, s->pkt) < 0) return false;
        if (avcodec_receive_frame(s->mjpeg, s->decoded) < 0) return false;
        src_fmt = (enum AVPixelFormat)s->decoded->format;
        src_w = s->decoded->width;
        src_h = s->decoded->height;
        for (int i = 0; i < 4; i++) {
            planes[i] = s->decoded->data[i];
            strides[i] = s->decoded->linesize[i];
        }
    } else if (s->v4l2_fmt == V4L2_PIX_FMT_YUYV) {
        if (len < (size_t)s->src_stride * (s->height - 1) + (size_t)s->width * 2) return false;
        src_fmt = AV_PIX_FMT_YUYV422;
        planes[0] = src;
        strides[0] = (int)s->src_stride;
    } else if (s->v4l2_fmt == V4L2_PIX_FMT_NV12) {
        // The chroma rows follow the last luma row, with the same padding.
        size_t rows = (size_t)s->height + (s->height + 1) / 2;
        if (len < s->src_stride * (rows - 1) + s->width) return false;
        src_fmt = AV_PIX_FMT_NV12;
        planes[0] = src;
        strides[0] = (int)s->src_stride;
        planes[1] = src + (size_t)s->src_stride * s->height;
        strides[1] = (int)s->src_stride;
    } else {
        return false;
    }

    if (src_fmt == AV_PIX_FMT_NONE || src_w <= 0 || src_h <= 0) return false;
    if (!s->sws || s->sws_fmt != src_fmt || s->sws_w != src_w || s->sws_h != src_h) {
        sws_freeContext(s->sws);
        s->sws = sws_getContext(src_w, src_h, src_fmt,
                                (int)s->width, (int)s->height, AV_PIX_FMT_BGRA,
                                SWS_FAST_BILINEAR, NULL, NULL, NULL);
        s->sws_fmt = src_fmt;
        s->sws_w = src_w;
        s->sws_h = src_h;
    }
    if (!s->sws) return false;

    uint8_t *dst_planes[4] = {dst, NULL, NULL, NULL};
    int dst_strides[4] = {(int)s->stride, 0, 0, 0};
    return sws_scale(s->sws, planes, strides, 0, src_h, dst_planes, dst_strides) == (int)s->height;
}

static void *capture_loop(void *arg) {
    struct capture_session *s = arg;
    for (;;) {
        pthread_mutex_lock(&s->lock);
        bool stop = s->stop_thread;
        pthread_mutex_unlock(&s->lock);
        if (stop) break;

        struct pollfd pfd = {.fd = s->v4l2_fd, .events = POLLIN};
        int pr = poll(&pfd, 1, 100);
        if (pr == 0) continue;
        if (pr < 0) {
            if (errno == EINTR) continue;
            pthread_mutex_lock(&s->lock);
            s->failed = true;
            pthread_cond_broadcast(&s->cond);
            pthread_mutex_unlock(&s->lock);
            break;
        }
        if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) {
            pthread_mutex_lock(&s->lock);
            s->failed = true;
            pthread_cond_broadcast(&s->cond);
            pthread_mutex_unlock(&s->lock);
            break;
        }

        struct v4l2_buffer buf = {.type = V4L2_BUF_TYPE_VIDEO_CAPTURE, .memory = V4L2_MEMORY_MMAP};
        if (xioctl(s->v4l2_fd, VIDIOC_DQBUF, &buf) < 0) {
            if (errno == EAGAIN) continue;
            pthread_mutex_lock(&s->lock);
            s->failed = true;
            pthread_cond_broadcast(&s->cond);
            pthread_mutex_unlock(&s->lock);
            break;
        }

        // Pick a shared-memory slot that is neither currently read by the client nor the previous latest.
        pthread_mutex_lock(&s->lock);
        uint32_t write_slot = 0;
        for (uint32_t k = 0; k < CAM_SLOTS; k++) {
            if (k != s->client_slot && k != s->latest_slot) {
                write_slot = k;
                break;
            }
        }
        pthread_mutex_unlock(&s->lock);

        bool decoded_ok = false;
        if (buf.index < s->buf_count && buf.bytesused > 0 &&
            buf.bytesused <= s->bufs[buf.index].length && !(buf.flags & V4L2_BUF_FLAG_ERROR)) {
            uint8_t *dst = s->shm_base + (uint64_t)write_slot * CAM_SLOT_BYTES;
            decoded_ok = decode_frame_to_bgra(s, s->bufs[buf.index].data, buf.bytesused, dst);
        }

        if (xioctl(s->v4l2_fd, VIDIOC_QBUF, &buf) < 0) {
            pthread_mutex_lock(&s->lock);
            s->failed = true;
            pthread_cond_broadcast(&s->cond);
            pthread_mutex_unlock(&s->lock);
            break;
        }

        if (decoded_ok) {
            int64_t ts = now_100ns();
            pthread_mutex_lock(&s->lock);
            s->latest_slot = write_slot;
            s->frame_seq++;
            s->frame_ts = ts;
            pthread_cond_signal(&s->cond);
            pthread_mutex_unlock(&s->lock);
        }
    }
    return NULL;
}

static void stop_stream(struct capture_session *s) {
    if (s->thread_running) {
        pthread_mutex_lock(&s->lock);
        s->stop_thread = true;
        pthread_cond_broadcast(&s->cond);
        pthread_mutex_unlock(&s->lock);
        pthread_join(s->thread, NULL);
        s->thread_running = false;
    }
    if (s->streaming) {
        enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        xioctl(s->v4l2_fd, VIDIOC_STREAMOFF, &type);
        s->streaming = false;
    }
    for (uint32_t i = 0; i < s->buf_count; i++) {
        if (s->bufs[i].data && s->bufs[i].data != MAP_FAILED) {
            munmap(s->bufs[i].data, s->bufs[i].length);
        }
        s->bufs[i].data = NULL;
        s->bufs[i].length = 0;
    }
    if (s->buf_count > 0 && s->v4l2_fd >= 0) {
        struct v4l2_requestbuffers req = {
            .count = 0, .type = V4L2_BUF_TYPE_VIDEO_CAPTURE, .memory = V4L2_MEMORY_MMAP,
        };
        xioctl(s->v4l2_fd, VIDIOC_REQBUFS, &req);
    }
    s->buf_count = 0;
    av_packet_free(&s->pkt);
    av_frame_free(&s->decoded);
    avcodec_free_context(&s->mjpeg);
    sws_freeContext(s->sws);
    s->sws = NULL;
    s->sws_fmt = AV_PIX_FMT_NONE;
    s->sws_w = s->sws_h = 0;
}

static bool start_stream(struct capture_session *s, uint32_t w, uint32_t h,
                         uint32_t fps_num, uint32_t fps_den, uint32_t cam_fmt) {
    stop_stream(s);
    if (w < 160 || h < 90 || w > CAM_MAX_WIDTH || h > CAM_MAX_HEIGHT) return false;

    uint32_t v4l2_fmt = cam_to_v4l2_fmt(cam_fmt);
    struct v4l2_format fmt = {
        .type = V4L2_BUF_TYPE_VIDEO_CAPTURE,
        .fmt.pix = {
            .width = w,
            .height = h,
            .pixelformat = v4l2_fmt,
            .field = V4L2_FIELD_ANY,
        },
    };
    if (xioctl(s->v4l2_fd, VIDIOC_S_FMT, &fmt) < 0) return false;
    if (fmt.fmt.pix.width > CAM_MAX_WIDTH || fmt.fmt.pix.height > CAM_MAX_HEIGHT) return false;
    if (!v4l2_to_cam_fmt(fmt.fmt.pix.pixelformat)) return false;

    if (fps_num > 0 && fps_den > 0) {
        struct v4l2_streamparm parm = {
            .type = V4L2_BUF_TYPE_VIDEO_CAPTURE,
            .parm.capture.timeperframe = {.numerator = fps_den, .denominator = fps_num},
        };
        xioctl(s->v4l2_fd, VIDIOC_S_PARM, &parm);
    }

    s->width = fmt.fmt.pix.width;
    s->height = fmt.fmt.pix.height;
    s->v4l2_fmt = fmt.fmt.pix.pixelformat;
    s->stride = s->width * 4;
    uint32_t row = s->v4l2_fmt == V4L2_PIX_FMT_YUYV ? s->width * 2 : s->width;
    s->src_stride = fmt.fmt.pix.bytesperline > row ? fmt.fmt.pix.bytesperline : row;

    if (s->v4l2_fmt == V4L2_PIX_FMT_MJPEG) {
        const AVCodec *codec = avcodec_find_decoder(AV_CODEC_ID_MJPEG);
        if (!codec || !(s->mjpeg = avcodec_alloc_context3(codec))) goto fail;
        s->mjpeg->thread_count = 1;
        if (avcodec_open2(s->mjpeg, codec, NULL) < 0) goto fail;
        if (!(s->decoded = av_frame_alloc()) || !(s->pkt = av_packet_alloc())) goto fail;
    }

    struct v4l2_requestbuffers req = {
        .count = V4L2_BUF_COUNT,
        .type = V4L2_BUF_TYPE_VIDEO_CAPTURE,
        .memory = V4L2_MEMORY_MMAP,
    };
    if (xioctl(s->v4l2_fd, VIDIOC_REQBUFS, &req) < 0 || req.count == 0) goto fail;
    if (req.count > V4L2_BUF_COUNT) req.count = V4L2_BUF_COUNT;

    for (uint32_t i = 0; i < req.count; i++) {
        struct v4l2_buffer buf = {
            .index = i, .type = V4L2_BUF_TYPE_VIDEO_CAPTURE, .memory = V4L2_MEMORY_MMAP,
        };
        if (xioctl(s->v4l2_fd, VIDIOC_QUERYBUF, &buf) < 0) goto fail;
        void *mem = mmap(NULL, buf.length, PROT_READ | PROT_WRITE, MAP_SHARED, s->v4l2_fd, buf.m.offset);
        if (mem == MAP_FAILED) goto fail;
        s->bufs[i] = (struct mmap_buf){.data = mem, .length = buf.length};
        s->buf_count = i + 1;
        if (xioctl(s->v4l2_fd, VIDIOC_QBUF, &buf) < 0) goto fail;
    }

    enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    if (xioctl(s->v4l2_fd, VIDIOC_STREAMON, &type) < 0) goto fail;
    s->streaming = true;

    pthread_mutex_lock(&s->lock);
    s->stop_thread = false;
    s->failed = false;
    s->latest_slot = CAM_SLOTS;
    s->client_slot = CAM_SLOTS;
    s->frame_seq = 0;
    pthread_mutex_unlock(&s->lock);

    if (pthread_create(&s->thread, NULL, capture_loop, s) != 0) goto fail;
    s->thread_running = true;
    return true;

fail:
    stop_stream(s);
    return false;
}

static void handle_list(int fd) {
    struct cam_device_info devs[CAM_MAX_DEVICES];
    char bus_info[CAM_MAX_DEVICES][32];
    bool shared_id[CAM_MAX_DEVICES] = {false};
    struct cam_mode_info *modes = calloc(CAM_MAX_DEVICES * CAM_MAX_MODES, sizeof(*modes));
    uint32_t count = 0;
    if (modes) {
        for (int i = 0; i < MAX_VIDEO_NODES && count < CAM_MAX_DEVICES; i++) {
            if (probe_device(i, &devs[count], bus_info[count], sizeof(bus_info[count]),
                             modes + (size_t)count * CAM_MAX_MODES)) {
                count++;
            }
        }
    }
    // spice2x selects cameras and saves their settings by this ID, so it has to be unique.
    for (uint32_t i = 0; i < count; i++) {
        for (uint32_t k = 0; k < count; k++) {
            if (k != i && strcmp(devs[i].symlink, devs[k].symlink) == 0) shared_id[i] = true;
        }
    }
    for (uint32_t i = 0; i < count; i++) {
        if (shared_id[i]) {
            build_symlink(atoi(devs[i].dev_path + strlen("/dev/video")), bus_info[i], true,
                          devs[i].symlink, sizeof(devs[i].symlink));
        }
    }
    struct cam_list_reply reply = {.ok = modes != NULL, .count = count};
    if (write_all(fd, &reply, sizeof(reply))) {
        for (uint32_t i = 0; i < count; i++) {
            if (!write_all(fd, &devs[i], sizeof(devs[i]))) break;
            if (!write_all(fd, modes + (size_t)i * CAM_MAX_MODES, devs[i].mode_count * sizeof(*modes))) break;
        }
    }
    free(modes);
}

static void handle_ctrl(int fd, uint32_t cmd) {
    struct cam_ctrl_req req = {0};
    struct cam_ctrl_reply reply = {0};
    if (!read_all(fd, &req, sizeof(req))) return;
    req.dev_path[sizeof(req.dev_path) - 1] = '\0';
    if (is_valid_dev_path(req.dev_path)) {
        int vfd = open(req.dev_path, O_RDWR | O_NONBLOCK | O_CLOEXEC);
        if (vfd >= 0) {
            if (cmd == CAM_CMD_SET_CTRL) {
                reply.ok = set_one_ctrl(vfd, req.prop, req.value, req.flags);
            } else {
                reply.ok = 1;
            }
            struct cam_ctrl_info info = {0};
            if (reply.ok && query_one_ctrl(vfd, req.prop, &info)) {
                reply.value = info.value;
                reply.flags = info.value_flags;
            } else if (cmd == CAM_CMD_GET_CTRL) {
                reply.ok = 0;
            }
            close(vfd);
        }
    }
    write_all(fd, &reply, sizeof(reply));
}

static void handle_open(int fd) {
    struct cam_open_req req = {0};
    struct cam_open_reply reply = {0};
    if (!read_all(fd, &req, sizeof(req))) return;
    req.dev_path[sizeof(req.dev_path) - 1] = '\0';

    int vfd = -1;
    uint32_t session_id = CAM_SESSIONS;
    struct cam_mode_info modes[CAM_MAX_MODES];
    uint32_t mode_count = 0;

    if (is_valid_dev_path(req.dev_path)) {
        vfd = open(req.dev_path, O_RDWR | O_NONBLOCK | O_CLOEXEC);
    }
    if (vfd >= 0) {
        mode_count = enum_device_modes(vfd, modes);
        if (mode_count > 0) {
            pthread_mutex_lock(&session_lock);
            for (uint32_t i = 0; i < CAM_SESSIONS; i++) {
                if (!session_used[i]) {
                    session_used[i] = true;
                    session_id = i;
                    break;
                }
            }
            pthread_mutex_unlock(&session_lock);
        }
    }

    if (vfd < 0 || session_id >= CAM_SESSIONS || mode_count == 0) {
        if (vfd >= 0) close(vfd);
        write_all(fd, &reply, sizeof(reply));
        return;
    }

    reply.ok = 1;
    reply.session = session_id;
    reply.mode_count = mode_count;
    for (uint32_t p = 0; p < CAM_CTRL_COUNT; p++) {
        query_one_ctrl(vfd, p, &reply.controls[p]);
    }
    if (!write_all(fd, &reply, sizeof(reply)) || !write_all(fd, modes, mode_count * sizeof(*modes))) {
        close(vfd);
        pthread_mutex_lock(&session_lock);
        session_used[session_id] = false;
        pthread_mutex_unlock(&session_lock);
        return;
    }

    struct capture_session s = {0};
    s.slot_index = session_id;
    s.v4l2_fd = vfd;
    snprintf(s.dev_path, sizeof(s.dev_path), "%s", req.dev_path);
    s.shm_base = (uint8_t *)shared + CAM_HEADER_BYTES + (uint64_t)session_id * CAM_REGION_BYTES;
    pthread_mutex_init(&s.lock, NULL);
    pthread_condattr_t cattr;
    pthread_condattr_init(&cattr);
    pthread_condattr_setclock(&cattr, CLOCK_MONOTONIC);
    pthread_cond_init(&s.cond, &cattr);
    pthread_condattr_destroy(&cattr);

    // The game can pause between frames for as long as it likes.
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &(struct timeval){0}, sizeof(struct timeval));

    uint64_t last_sent_seq = 0;
    struct cam_session_cmd cmd = {0};
    while (read_all(fd, &cmd, sizeof(cmd))) {
        if (cmd.cmd == CAM_CMD_SET_FORMAT) {
            bool ok = start_stream(&s, cmd.width, cmd.height, cmd.fps_num, cmd.fps_den, cmd.format);
            last_sent_seq = 0;
            struct cam_format_reply fr = {
                .ok = ok ? 1 : 0,
                .width = ok ? s.width : 0,
                .height = ok ? s.height : 0,
                .stride = ok ? s.stride : 0,
            };
            if (!write_all(fd, &fr, sizeof(fr))) break;
        } else if (cmd.cmd == CAM_CMD_NEXT_FRAME) {
            struct cam_frame_reply r = {.status = CAM_FRAME_ERROR};
            if (s.streaming) {
                uint32_t timeout_ms = cmd.timeout_ms ? cmd.timeout_ms : 100;
                if (timeout_ms > 2000) timeout_ms = 2000;
                struct timespec deadline;
                clock_gettime(CLOCK_MONOTONIC, &deadline);
                deadline.tv_sec += timeout_ms / 1000;
                deadline.tv_nsec += (long)(timeout_ms % 1000) * 1000000L;
                if (deadline.tv_nsec >= 1000000000L) {
                    deadline.tv_sec++;
                    deadline.tv_nsec -= 1000000000L;
                }
                pthread_mutex_lock(&s.lock);
                while (!s.failed && s.frame_seq == last_sent_seq) {
                    if (pthread_cond_timedwait(&s.cond, &s.lock, &deadline) == ETIMEDOUT) break;
                }
                if (s.failed) {
                    r.status = CAM_FRAME_ERROR;
                } else if (s.frame_seq != last_sent_seq && s.latest_slot < CAM_SLOTS) {
                    s.client_slot = s.latest_slot;
                    last_sent_seq = s.frame_seq;
                    r.status = CAM_FRAME_OK;
                    r.slot = s.client_slot;
                    r.width = s.width;
                    r.height = s.height;
                    r.stride = s.stride;
                    r.timestamp_100ns = s.frame_ts;
                } else {
                    r.status = CAM_FRAME_TIMEOUT;
                }
                pthread_mutex_unlock(&s.lock);
            }
            if (!write_all(fd, &r, sizeof(r))) break;
        } else {
            break;
        }
    }

    stop_stream(&s);
    close(s.v4l2_fd);
    pthread_cond_destroy(&s.cond);
    pthread_mutex_destroy(&s.lock);
    pthread_mutex_lock(&session_lock);
    session_used[session_id] = false;
    pthread_mutex_unlock(&session_lock);
}

static void *serve(void *arg) {
    int fd = (int)(intptr_t)arg;
    int yes = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes));
    // Don't let a client that says nothing keep a thread.
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &(struct timeval){.tv_sec = 5}, sizeof(struct timeval));

    struct cam_hello hello = {0};
    if (read_all(fd, &hello, sizeof(hello)) &&
        hello.magic == CAM_MAGIC && hello.version == CAM_VERSION &&
        memcmp(hello.token, shared->token, sizeof(hello.token)) == 0) {
        if (hello.cmd == CAM_CMD_LIST) {
            handle_list(fd);
        } else if (hello.cmd == CAM_CMD_OPEN) {
            handle_open(fd);
        } else if (hello.cmd == CAM_CMD_GET_CTRL || hello.cmd == CAM_CMD_SET_CTRL) {
            handle_ctrl(fd, hello.cmd);
        }
    }
    close(fd);
    return NULL;
}

static volatile sig_atomic_t stopping;
static void stop_on_signal(int sig) {
    (void)sig;
    stopping = 1;
}

int main(int argc, char **argv) {
    int shared_fd = -1;
    if (argc == 3 && strcmp(argv[1], "--fd") == 0) {
        shared_fd = atoi(argv[2]);
    }
    if (shared_fd < 0) {
        fputs("Usage: spice2tux-camera --fd N\n", stderr);
        return 2;
    }

    prctl(PR_SET_PDEATHSIG, SIGTERM);
    struct sigaction sa = {.sa_handler = stop_on_signal};
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);
    av_log_set_level(AV_LOG_QUIET);

    if (ftruncate(shared_fd, (off_t)CAM_FILE_BYTES) < 0) {
        perror("spice2tux-camera: ftruncate");
        return 1;
    }
    shared = mmap(NULL, CAM_FILE_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, shared_fd, 0);
    if (shared == MAP_FAILED) {
        perror("spice2tux-camera: mmap");
        return 1;
    }

    uint8_t token[16];
    if (getrandom(token, sizeof(token), 0) != (ssize_t)sizeof(token)) {
        perror("spice2tux-camera: getrandom");
        return 1;
    }

    int listener = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    struct sockaddr_in addr = {
        .sin_family = AF_INET,
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
    };
    socklen_t addr_len = sizeof(addr);
    if (listener < 0 || bind(listener, (struct sockaddr *)&addr, sizeof(addr)) < 0 ||
        listen(listener, 16) < 0 || getsockname(listener, (struct sockaddr *)&addr, &addr_len) < 0) {
        perror("spice2tux-camera: listen");
        return 1;
    }

    shared->magic = CAM_MAGIC;
    shared->version = CAM_VERSION;
    shared->port = ntohs(addr.sin_port);
    memcpy(shared->token, token, sizeof(token));

    puts("ready");
    fflush(stdout);

    while (!stopping) {
        int client = accept4(listener, NULL, NULL, SOCK_CLOEXEC);
        if (client < 0) {
            if (errno == EINTR || errno == ECONNABORTED) continue;
            if (errno == EMFILE || errno == ENFILE || errno == ENOBUFS || errno == ENOMEM) {
                // Too many clients. Keep the open cameras running until some leave.
                usleep(100000);
                continue;
            }
            perror("spice2tux-camera: accept");
            break;
        }
        pthread_t t;
        if (pthread_create(&t, NULL, serve, (void *)(intptr_t)client) == 0) {
            pthread_detach(t);
        } else {
            close(client);
        }
    }

    // Sessions can still be writing frames. The mapping goes away with the process.
    close(listener);
    return 0;
}
