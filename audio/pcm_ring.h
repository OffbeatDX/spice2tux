#pragma once

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

// Lock-free single-producer (Wine game mixer) / single-consumer (native
// PipeWire RT process callback) stereo PCM ring buffer.
//
// Frame counters are monotonically increasing uint32_t values that wrap modulo
// 2^32; only the low bits index the power-of-two sample array.
#define PCM_CAPACITY 4096u
#define PCM_DEFAULT_BLOCK 64u
#define PCM_DEFAULT_RESERVE 128u
#define PCM_ULTRA_LOW_RESERVE 64u
#define PCM_MIN_BLOCK 16u
#define PCM_MAX_BLOCK 1024u
#define PCM_DEFAULT_RATE 44100u
#define PCM_MAGIC 0x53505703u

// What the threads that make the sound call themselves, so that the bridge finds them. Up to 15 characters.
#define PCM_THREAD_NAME "s2t-sound-%05x"

#if (PCM_CAPACITY & (PCM_CAPACITY - 1)) != 0
#error PCM_CAPACITY must be a power of two
#endif
#if 3 * PCM_MAX_BLOCK > PCM_CAPACITY
#error PCM ring too small for the largest supported block size
#endif

static inline bool pcm_block_valid(uint32_t n) {
    return n >= PCM_MIN_BLOCK && n <= PCM_MAX_BLOCK && (n & (n - 1)) == 0;
}

static inline bool pcm_quantum_valid(uint32_t n) {
    return pcm_block_valid(n);
}

// Minimum queue depth. It outweighs small blocks, so 16-frame blocks get a shorter one to cut the delay.
static inline uint32_t pcm_reserve(uint32_t block) {
    return block < 32u ? PCM_ULTRA_LOW_RESERVE : PCM_DEFAULT_RESERVE;
}

static inline bool pcm_rate_valid(uint32_t rate) {
    return rate == 44100u || rate == 48000u;
}

struct stereo_frame {
    int32_t left;
    int32_t right;
};

struct pcm_ring {
    uint32_t magic;
    uint32_t quantum;
    uint32_t block;
    uint32_t reserve;
    uint32_t running;
    uint32_t written;
    uint32_t rate;
    uint32_t pad[9];
    uint32_t consumed;
    uint32_t underruns;
    uint32_t missing;
    uint32_t callbacks;
    uint32_t request;
    uint32_t peak_request;
    uint32_t output_delay; // estimated downstream delay in stream frames
    uint32_t priority_requests; // threads that asked for a higher priority so far
    uint32_t thread_tag; // tells the threads of this launch from others
    uint32_t card; // a number for the USB sound card in use, or 0
    uint32_t card_gaps; // times it ran dry
    uint32_t card_queue; // how far ahead it gets its sound, from enum usb_queue_level
    uint32_t reserved[4];
    struct stereo_frame samples[PCM_CAPACITY];
};

static inline uint32_t pcm_load(const uint32_t *p) {
    return __atomic_load_n(p, __ATOMIC_ACQUIRE);
}

static inline void pcm_store(uint32_t *p, uint32_t n) {
    __atomic_store_n(p, n, __ATOMIC_RELEASE);
}

// Safe SPSC occupancy helper: ALWAYS load consumed BEFORE written so that
// concurrent progress by both endpoints can never cause unsigned underflow.
static inline uint32_t pcm_queued(const struct pcm_ring *r) {
    const uint32_t read = pcm_load(&r->consumed);
    const uint32_t write = pcm_load(&r->written);
    return write - read;
}

// Target queue depth in frames: keep room for a complete PipeWire graph period
// plus one mixer block across wraparound, bounded away from ring saturation.
static inline uint32_t pcm_target(const struct pcm_ring *r, uint32_t request) {
    if (request >= PCM_CAPACITY - 2u * r->block) {
        return PCM_CAPACITY - r->block;
    }
    const uint32_t target = request + r->block;
    return target < r->reserve ? r->reserve : target;
}

// Producer-side push. Caller ensures free space >= n before calling.
static inline uint32_t pcm_push(struct pcm_ring *r, const struct stereo_frame *samples, uint32_t n) {
    const uint32_t read = pcm_load(&r->consumed);
    const uint32_t written = pcm_load(&r->written);
    const uint32_t at = written & (PCM_CAPACITY - 1u);
    const uint32_t first = n < (PCM_CAPACITY - at) ? n : (PCM_CAPACITY - at);
    memcpy(r->samples + at, samples, first * sizeof(*samples));
    if (n > first) {
        memcpy(r->samples, samples + first, (n - first) * sizeof(*samples));
    }
    const uint32_t before = written - read;
    pcm_store(&r->written, written + n);
    return before;
}

// Consumer-side pull (PipeWire RT thread only). Always fills all n frames.
static inline void pcm_pull(struct pcm_ring *r, bool *started, void *out, uint32_t n) {
    const uint32_t stride = sizeof(struct stereo_frame);
    // Before written, so a flush also drops what the producer pushed last.
    const uint32_t state = pcm_load(&r->running);
    const uint32_t read = pcm_load(&r->consumed);
    const uint32_t written = pcm_load(&r->written);
    const uint32_t available = written - read;
    uint32_t take = 0;

    if (state != 1u) {
        *started = false;
        // Producer requested a flush (state == 2); only the consumer updates
        // consumed, then acknowledges by clearing running to 0.
        if (state == 2u) {
            pcm_store(&r->consumed, written);
            pcm_store(&r->running, 0u);
        }
    } else {
        // Fill the whole queue at the start. After a dropout, a cycle and a spare block are enough to go on, because
        // the producer catches up faster than sound plays.
        const uint32_t target = pcm_target(r, n);
        const uint32_t resume = n + r->block;
        if (available >= (pcm_load(&r->underruns) && resume < target ? resume : target)) {
            *started = true;
        }
        if (*started) {
            take = available < n ? available : n;
            const uint32_t at = read & (PCM_CAPACITY - 1u);
            const uint32_t first = take < (PCM_CAPACITY - at) ? take : (PCM_CAPACITY - at);
            memcpy(out, r->samples + at, first * stride);
            if (take > first) {
                memcpy((char *)out + first * stride, r->samples, (take - first) * stride);
            }
            pcm_store(&r->consumed, read + take);
            if (take < n) {
                pcm_store(&r->underruns, pcm_load(&r->underruns) + 1u);
                *started = false;
            }
        }
        if (take < n && pcm_load(&r->underruns)) {
            pcm_store(&r->missing, pcm_load(&r->missing) + (n - take));
        }
    }

    if (take < n) {
        memset((char *)out + take * stride, 0, (n - take) * stride);
    }
    pcm_store(&r->request, n);
    if (n > pcm_load(&r->peak_request)) {
        pcm_store(&r->peak_request, n);
    }
    pcm_store(&r->callbacks, pcm_load(&r->callbacks) + 1u);
}
