#pragma once

// Notices when a sound card runs dry, which is heard as a crackle.
//
// PipeWire doesn't tell programs about this, but it starts the card again each time, and Linux writes down when that
// was. Several gaps between two looks count as one.
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#define CARD_WINDOW 40u  // Looks, so 10 seconds.
#define CARD_WINDOW_GAPS 5u
#define CARD_WINDOWS 12u  // The last 2 minutes.
#define CARD_WINDOWS_WITH_GAPS 6u

struct card_watch {
    char path[64];  // Empty if the card isn't known.
    char started[32];  // Empty until the first look.
};

// Whether crackling goes on. One busy moment, such as a loading screen, isn't enough.
struct card_trouble {
    unsigned looks, gaps;
    bool before;  // The last window was bad too.
    unsigned recent;  // Which of the last windows had any gap, one bit each.
};

static inline void card_watch_start(struct card_watch *w, uint32_t card, uint32_t device, uint32_t subdevice) {
    snprintf(w->path, sizeof(w->path), "/proc/asound/card%u/pcm%up/sub%u/status", card, device, subdevice);
    w->started[0] = 0;
}

// Call this when the card stops or starts for another reason.
static inline void card_watch_forget(struct card_watch *w) {
    w->started[0] = 0;
}

// Returns whether the card ran dry since the last look.
static inline bool card_watch_look(struct card_watch *w) {
    char text[512];
    if (!w->path[0]) {
        return false;
    }
    const int fd = open(w->path, O_RDONLY | O_CLOEXEC);
    const ssize_t size = fd < 0 ? -1 : read(fd, text, sizeof(text) - 1);
    if (fd >= 0) {
        close(fd);
    }
    text[size > 0 ? size : 0] = 0;
    char started[sizeof(w->started)] = {0};
    const char *line = strstr(text, "trigger_time:");
    if (!strstr(text, "state: RUNNING") || !line || sscanf(line, "trigger_time: %31s", started) != 1) {
        card_watch_forget(w);
        return false;
    }
    const bool again = w->started[0] && strcmp(w->started, started) != 0;
    memcpy(w->started, started, sizeof(started));
    return again;
}

// Call this after each look. Returns true once two windows in a row were bad, or half of the recent ones had a gap.
static inline bool card_trouble_look(struct card_trouble *t, bool gap) {
    t->gaps += gap;
    if (++t->looks < CARD_WINDOW) {
        return false;
    }
    const bool bad = t->gaps >= CARD_WINDOW_GAPS;
    const unsigned recent = (t->recent << 1 | (t->gaps > 0)) & ((1u << CARD_WINDOWS) - 1u);
    const bool lasting = (bad && t->before)
        || (t->gaps && (unsigned)__builtin_popcount(recent) >= CARD_WINDOWS_WITH_GAPS);
    *t = lasting ? (struct card_trouble){0} : (struct card_trouble){ .before = bad, .recent = recent };
    return lasting;
}
