/* What SpiceCamera.dll and spice2tux-camera say to each other.
 *
 * Decoded BGRA frames go through a sparse file mapped by both sides. Control messages
 * go through a loopback TCP socket, because it wakes a Linux process from any version
 * of Wine without polling. The file is private to the player and holds the port and a
 * random token so other local users cannot connect. */
#pragma once

#include <stdint.h>

#define CAM_MAGIC 0x43325453u /* "ST2C" */
#define CAM_VERSION 1u
#define CAM_SESSIONS 4u
#define CAM_SLOTS 3u
#define CAM_MAX_WIDTH 3840u
#define CAM_MAX_HEIGHT 2160u
/* Wine maps files at multiples of 64 KiB. */
#define CAM_HEADER_BYTES 65536u
/* Multiple of 64 KiB, large enough for a 4K BGRA frame. Sparse, so unused slots take no RAM. */
#define CAM_SLOT_BYTES (4096u * 2160u * 4u)
#define CAM_REGION_BYTES ((uint64_t)CAM_SLOT_BYTES * CAM_SLOTS)
#define CAM_FILE_BYTES (CAM_HEADER_BYTES + CAM_REGION_BYTES * CAM_SESSIONS)

#define CAM_MAX_DEVICES 16u
#define CAM_MAX_MODES 128u
#define CAM_CTRL_COUNT 7u

/* Matches DirectShow CameraControl_Flags_Auto / CameraControl_Flags_Manual. */
#define CAM_CTRL_FLAG_AUTO 1u
#define CAM_CTRL_FLAG_MANUAL 2u

/* V4L2 pixel format tags reported in cam_mode_info.format. */
#define CAM_FMT_MJPG 1u
#define CAM_FMT_YUYV 2u
#define CAM_FMT_NV12 3u

enum cam_cmd_type {
    CAM_CMD_LIST = 1,
    CAM_CMD_OPEN = 2,
    CAM_CMD_SET_FORMAT = 3,
    CAM_CMD_NEXT_FRAME = 4,
    CAM_CMD_GET_CTRL = 5,
    CAM_CMD_SET_CTRL = 6,
};

enum cam_frame_status {
    CAM_FRAME_ERROR = 0,
    CAM_FRAME_OK = 1,
    CAM_FRAME_TIMEOUT = 2,
};

struct cam_file_header {
    uint32_t magic, version, port;
    uint8_t token[16];
};

struct cam_hello {
    uint32_t magic, version, cmd;
    uint8_t token[16];
};

struct cam_mode_info {
    uint32_t width, height;
    uint32_t fps_num, fps_den;
    uint32_t format; /* CAM_FMT_* */
};

struct cam_ctrl_info {
    int32_t min_val, max_val, step, default_val;
    uint32_t caps_flags; /* 0 = unsupported */
    int32_t value;
    uint32_t value_flags;
};

struct cam_device_info {
    char dev_path[64];
    char friendly_name[128];
    char symlink[256];
    uint32_t mode_count;
    struct cam_ctrl_info controls[CAM_CTRL_COUNT];
};

/* CAM_CMD_LIST reply: followed by count * (cam_device_info + mode_count * cam_mode_info). */
struct cam_list_reply {
    uint32_t ok, count;
};

/* CAM_CMD_OPEN request (after cam_hello). */
struct cam_open_req {
    char dev_path[64];
};

/* CAM_CMD_OPEN reply: followed by mode_count * cam_mode_info. */
struct cam_open_reply {
    uint32_t ok, session, mode_count;
    struct cam_ctrl_info controls[CAM_CTRL_COUNT];
};

/* Session command header (sent on an open session socket). */
struct cam_session_cmd {
    uint32_t cmd;
    uint32_t width, height, fps_num, fps_den, format;
    uint32_t timeout_ms;
};

/* CAM_CMD_SET_FORMAT reply. */
struct cam_format_reply {
    uint32_t ok, width, height, stride;
};

/* CAM_CMD_NEXT_FRAME reply. */
struct cam_frame_reply {
    uint32_t status; /* CAM_FRAME_* */
    uint32_t slot, width, height, stride;
    int64_t timestamp_100ns;
};

/* CAM_CMD_GET_CTRL / CAM_CMD_SET_CTRL request (after cam_hello). */
struct cam_ctrl_req {
    char dev_path[64];
    uint32_t prop;
    int32_t value;
    uint32_t flags;
};

struct cam_ctrl_reply {
    uint32_t ok;
    int32_t value;
    uint32_t flags;
};
