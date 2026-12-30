#pragma once

#include <stdbool.h>
#include <stdint.h>

#define USB_QUEUE_PERIOD "api.alsa.period-size"
#define USB_QUEUE_COUNT "api.alsa.period-num"

// PipeWire's settings for a sound card. 0 leaves the choice to PipeWire.
struct usb_queue_size {
    uint32_t period;  // Frames. PipeWire halves it for USB cards.
    uint32_t count;
    bool fixed;  // The player or profile picked another way to run the card, so leave it alone.
};

// Frames per cycle at the card's rate, for a stream that asked for `quantum` frames at `latency_rate`. A fixed setting
// or a card with a higher minimum can make the real one longer.
static inline uint32_t usb_queue_cycle(uint32_t quantum, uint32_t latency_rate, uint32_t duration, uint32_t rate) {
    const uint32_t wanted = rate ? (uint32_t)(((uint64_t)quantum * rate + latency_rate - 1u) / latency_rate) : quantum;
    return duration > wanted ? duration : wanted;
}

// The buffer has to hold two cycles plus the two periods PipeWire keeps as a margin. A shorter queue that the player
// already set up stays.
static inline struct usb_queue_size usb_queue_size(uint32_t cycle, struct usb_queue_size old) {
    uint32_t period = cycle < 64u ? 16u : cycle / 4u;
    if (old.fixed) {
        return old;
    }
    if (old.period >= 2u && old.period / 2u < period) {
        period = old.period / 2u;
    }
    const uint32_t count = (2u * cycle + period - 1u) / period + 2u;
    if (old.count && old.period == 2u * period && old.count <= count) {
        return old;
    }
    return (struct usb_queue_size){ .period = 2u * period, .count = count };
}
