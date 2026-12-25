// LD_PRELOAD library that gives spice2tux-camera pretend webcams, so its tests need no hardware.
//   FAKE_CAMERAS  number of /dev/videoN nodes
//   FAKE_FORMAT   yuyv or nv12
//   FAKE_SYSFS    folder that stands in for /sys/class/video4linux
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

enum { WIDTH = 160, HEIGHT = 96, PADDING = 32, BUFFERS = 4, BUFFER_BYTES = 65536, LUMA = 200 };

static int camera_of[1024]; // fd -> node + 1
static int queue[1024][BUFFERS], head[1024], tail[1024];
static int exposure_mode = V4L2_EXPOSURE_AUTO;

static bool nv12(void) {
    const char *format = getenv("FAKE_FORMAT");
    return format && strcmp(format, "nv12") == 0;
}

static int row_bytes(void) { return nv12() ? WIDTH : WIDTH * 2; }

int open(const char *path, int flags, ...) {
    if (strncmp(path, "/dev/video", 10) == 0) {
        const char *cameras = getenv("FAKE_CAMERAS");
        int node = atoi(path + 10);
        if (node >= (cameras ? atoi(cameras) : 1)) {
            errno = ENOENT;
            return -1;
        }
        int fd = memfd_create("camera", 0);
        if (fd < 0 || fd >= 1024 || ftruncate(fd, BUFFERS * BUFFER_BYTES) < 0) return -1;
        camera_of[fd] = node + 1;
        head[fd] = tail[fd] = 0;
        return fd;
    }
    va_list args;
    va_start(args, flags);
    int mode = va_arg(args, int);
    va_end(args);
    int (*real)(const char *, int, ...) = (int (*)(const char *, int, ...))dlsym(RTLD_NEXT, "open");
    return real(path, flags, mode);
}

static const char *redirect(const char *path, char *out, size_t size) {
    static const char prefix[] = "/sys/class/video4linux/";
    const char *root = getenv("FAKE_SYSFS");
    if (!root || strncmp(path, prefix, sizeof(prefix) - 1) != 0) return path;
    snprintf(out, size, "%s/%s", root, path + sizeof(prefix) - 1);
    return out;
}

FILE *fopen(const char *path, const char *mode) {
    char other[4096];
    FILE *(*real)(const char *, const char *) = (FILE * (*)(const char *, const char *)) dlsym(RTLD_NEXT, "fopen");
    return real(redirect(path, other, sizeof(other)), mode);
}

char *realpath(const char *path, char *resolved) {
    char other[4096];
    char *(*real)(const char *, char *) = (char *(*)(const char *, char *))dlsym(RTLD_NEXT, "realpath");
    return real(redirect(path, other, sizeof(other)), resolved);
}

// The picture is plain grey. The padding isn't, so reading it as picture shows.
static void draw(int fd, int index) {
    uint8_t *frame = mmap(NULL, BUFFER_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, fd, index * BUFFER_BYTES);
    if (frame == MAP_FAILED) return;
    int stride = row_bytes() + PADDING;
    memset(frame, 0, BUFFER_BYTES);
    for (int y = 0; y < HEIGHT * (nv12() ? 3 : 2) / 2; y++) {
        for (int x = 0; x < row_bytes(); x++) {
            bool luma = nv12() ? y < HEIGHT : x % 2 == 0;
            frame[y * stride + x] = luma ? LUMA : 128;
        }
    }
    munmap(frame, BUFFER_BYTES);
}

int ioctl(int fd, unsigned long request, ...) {
    va_list args;
    va_start(args, request);
    void *arg = va_arg(args, void *);
    va_end(args);
    if (fd < 0 || fd >= 1024 || !camera_of[fd]) {
        errno = ENOTTY;
        return -1;
    }
    switch (request) {
    case VIDIOC_QUERYCAP: {
        struct v4l2_capability *cap = arg;
        memset(cap, 0, sizeof(*cap));
        strcpy((char *)cap->card, "Fake Camera");
        // Nodes 0 to 2 are one webcam. Every other node is a webcam of its own.
        sprintf((char *)cap->bus_info, "usb-0000:00:14.0-%d", camera_of[fd] <= 3 ? 1 : camera_of[fd]);
        cap->capabilities = V4L2_CAP_VIDEO_CAPTURE | V4L2_CAP_STREAMING;
        return 0;
    }
    case VIDIOC_ENUM_FMT: {
        struct v4l2_fmtdesc *format = arg;
        if (format->index) break;
        format->pixelformat = nv12() ? V4L2_PIX_FMT_NV12 : V4L2_PIX_FMT_YUYV;
        return 0;
    }
    case VIDIOC_ENUM_FRAMESIZES: {
        struct v4l2_frmsizeenum *size = arg;
        if (size->index) break;
        size->type = V4L2_FRMSIZE_TYPE_DISCRETE;
        size->discrete.width = WIDTH;
        size->discrete.height = HEIGHT;
        return 0;
    }
    case VIDIOC_S_FMT: {
        struct v4l2_format *format = arg;
        format->fmt.pix.width = WIDTH;
        format->fmt.pix.height = HEIGHT;
        format->fmt.pix.bytesperline = (uint32_t)(row_bytes() + PADDING);
        return 0;
    }
    case VIDIOC_REQBUFS: {
        struct v4l2_requestbuffers *buffers = arg;
        if (buffers->count > BUFFERS) buffers->count = BUFFERS;
        head[fd] = tail[fd] = 0;
        return 0;
    }
    case VIDIOC_QUERYBUF: {
        struct v4l2_buffer *buffer = arg;
        buffer->length = BUFFER_BYTES;
        buffer->m.offset = buffer->index * BUFFER_BYTES;
        return 0;
    }
    case VIDIOC_QBUF:
        queue[fd][tail[fd]++ % BUFFERS] = (int)((struct v4l2_buffer *)arg)->index;
        return 0;
    case VIDIOC_DQBUF: {
        struct v4l2_buffer *buffer = arg;
        usleep(5000);
        buffer->index = (uint32_t)queue[fd][head[fd]++ % BUFFERS];
        buffer->bytesused = (uint32_t)((row_bytes() + PADDING) * HEIGHT * (nv12() ? 3 : 2) / 2);
        buffer->flags = 0;
        draw(fd, (int)buffer->index);
        return 0;
    }
    case VIDIOC_STREAMON:
    case VIDIOC_STREAMOFF:
    case VIDIOC_S_PARM:
        return 0;
    // Exposure has full auto and manual, but no aperture priority.
    case VIDIOC_QUERYCTRL: {
        struct v4l2_queryctrl *control = arg;
        if (control->id != V4L2_CID_EXPOSURE_ABSOLUTE && control->id != V4L2_CID_EXPOSURE_AUTO) break;
        control->minimum = 1;
        control->maximum = 1000;
        control->step = 1;
        control->default_value = 100;
        control->flags = 0;
        return 0;
    }
    case VIDIOC_QUERYMENU: {
        struct v4l2_querymenu *item = arg;
        if (item->id != V4L2_CID_EXPOSURE_AUTO || item->index > V4L2_EXPOSURE_MANUAL) break;
        return 0;
    }
    case VIDIOC_G_CTRL: {
        struct v4l2_control *control = arg;
        control->value = control->id == V4L2_CID_EXPOSURE_AUTO ? exposure_mode : 100;
        return 0;
    }
    case VIDIOC_S_CTRL: {
        struct v4l2_control *control = arg;
        if (control->id != V4L2_CID_EXPOSURE_AUTO) return 0;
        if (control->value > V4L2_EXPOSURE_MANUAL) break;
        exposure_mode = control->value;
        return 0;
    }
    }
    errno = EINVAL;
    return -1;
}
