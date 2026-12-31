#pragma once

#include <stdbool.h>
#include <stdint.h>

#define USB_QUEUE_PERIOD "api.alsa.period-size"
#define USB_QUEUE_COUNT "api.alsa.period-num"
#define USB_QUEUE_TRANSFERS 12u  // Linux hands a card up to this many periods ahead of time.

// How far ahead a card gets its sound. A longer queue adds delay, but lasts longer when PipeWire runs late.
// The launcher saves these numbers, so don't change them.
enum usb_queue_level {
    USB_QUEUE_SHORT,
    USB_QUEUE_FULL,  // All the transfers Linux can use, but still with short periods.
    USB_QUEUE_UNTOUCHED,  // The way PipeWire or the player set the card up.
};

// PipeWire's settings for a sound card. 0 leaves the choice to PipeWire.
struct usb_queue_size {
    uint32_t period;  // Frames. PipeWire halves it for USB cards.
    uint32_t count;
    bool fixed;  // The player or profile picked another way to run the card, so leave it alone.
};

// Frames per cycle at the card's rate, for a stream that asked for `quantum` frames at `latency_rate` and gets
// `frames` of its own at `rate`. A fixed quantum or a higher minimum can make the cycle longer than it asked for.
static inline uint32_t usb_queue_cycle(uint32_t quantum, uint32_t latency_rate, uint32_t frames, uint32_t rate,
                                       uint32_t card_rate) {
    const uint32_t wanted = (uint32_t)(((uint64_t)quantum * card_rate + latency_rate - 1u) / latency_rate);
    const uint32_t real = (uint32_t)(((uint64_t)frames * card_rate + rate / 2u) / rate);
    return real > wanted + wanted / 2u ? real : wanted;  // Resampling makes `frames` go up and down a little.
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

// The size for a level. Goes on to the next level if this one wouldn't change much.
static inline struct usb_queue_size usb_queue_size_at(enum usb_queue_level *level, uint32_t cycle,
                                                      struct usb_queue_size old) {
    struct usb_queue_size size = usb_queue_size(cycle, old);
    if (*level == USB_QUEUE_FULL) {
        const uint32_t count = USB_QUEUE_TRANSFERS + 2u;
        if (size.count + 2u >= USB_QUEUE_TRANSFERS || (old.count && old.period == size.period && old.count <= count)) {
            *level = USB_QUEUE_UNTOUCHED;
        }
        size.count = count;
    }
    if (old.fixed || *level == USB_QUEUE_UNTOUCHED || (size.period == old.period && size.count == old.count)) {
        *level = USB_QUEUE_UNTOUCHED;
        return old;
    }
    return size;
}
