/* What nvEncodeAPI64.dll and spice2tux-encoder say to each other.
 *
 * Raw frames go through a file both sides map. Everything else goes through a loopback socket, because it's the
 * one thing that can wake a Linux program from any version of Wine without polling. The file is private to the
 * player and holds the port and a random token, so other users can't connect. */
#pragma once

#include <stdint.h>

#define ENC_MAGIC 0x45325453u /* "ST2E" */
#define ENC_VERSION 1u
#define ENC_SESSIONS 4u
#define ENC_SLOTS 4u
#define ENC_MAX_SIDE 4096u
/* Wine maps files at multiples of 64 KiB. */
#define ENC_HEADER_BYTES 65536u
/* The largest BGRA frame. The file is sparse, so only frames that are used take memory. */
#define ENC_SLOT_BYTES (ENC_MAX_SIDE * ENC_MAX_SIDE * 4u)
#define ENC_REGION_BYTES (ENC_SLOT_BYTES * ENC_SLOTS)
#define ENC_FILE_BYTES (ENC_HEADER_BYTES + (uint64_t)ENC_REGION_BYTES * ENC_SESSIONS)
#define ENC_MAX_PACKET (32u * 1024u * 1024u)

struct enc_file_header {
    uint32_t magic, version, port;
    uint8_t token[16];
};

/* The GPU that draws the game. Zero vendor: unknown. */
struct enc_gpu {
    uint32_t vendor, device;
    uint32_t has_pci, domain, bus, slot, function;
};

struct enc_open {
    uint32_t magic, version;
    uint8_t token[16];
    uint32_t width, height, fps_num, fps_den;
    uint32_t qp_p, qp_i, gop;
    uint32_t profile; /* profile_idc: 66, 77 or 100 */
    struct enc_gpu gpu;
};

/* Followed by `headers` bytes of SPS and PPS. */
struct enc_opened {
    uint32_t ok, session, headers;
    char name[64];
};

struct enc_frame {
    uint32_t slot, force_idr;
};

/* Followed by `bytes` bytes of Annex B H.264. Zero bytes: the frame failed. */
struct enc_packet {
    uint32_t bytes, idr;
};
