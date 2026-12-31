#pragma once

// Shortens a USB sound card's queue while a game plays.
//
// Linux hands a USB sound card up to 12 transfers ahead of time, one per ALSA period, and never more than the ALSA
// buffer holds. PipeWire asks for the largest buffer it can get, so every sound waits behind all 12: 4 ms with
// 16-frame periods, and up to 18 ms if a desktop app opened the card with long ones. A short buffer cuts that wait.
//
// Other apps still play meanwhile, because PipeWire keeps its cycle below half of the card's buffer. The old values
// are put back when the game's stream moves to another card or ends.
//
// The card runs dry if PipeWire is late by more than the queue holds, so a card can get a longer one.
#include <pipewire/pipewire.h>
#include <spa/param/audio/format-utils.h>
#include <spa/param/props.h>
#include <spa/pod/builder.h>
#include <spa/pod/iter.h>

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "card_watch.h"
#include "pcm_ring.h"
#include "usb_queue_size.h"

#define USB_QUEUE_LINKS 16
#define USB_QUEUE_CHECKS 4
#define USB_QUEUE_CARDS 8

struct usb_queue_link {
    uint32_t id;  // 0 for none.
    uint32_t node;
    bool skip;  // The node isn't a USB sound card, but another kind of card or an app that records the stream.
};

struct usb_queue_card {
    uint32_t card;  // From usb_queue_card_number, or 0 for none.
    enum usb_queue_level level;
};

struct usb_queue {
    struct pw_stream *stream;
    uint32_t quantum, latency_rate;  // What the stream asks for.
    uint32_t rate;
    const uint32_t *frames;  // What it gets in each cycle.
    void (*settled)(void *data);  // The card runs the way it will stay. Called for every card the stream moves to.
    void *data;

    struct pw_core *core;
    struct pw_registry *registry;
    struct pw_node *sink;
    struct spa_hook core_listener, registry_listener, sink_listener;
    uint32_t stream_id;
    uint32_t sink_id;
    struct usb_queue_link links[USB_QUEUE_LINKS];  // From the stream to other nodes, one per channel.
    struct usb_queue_card cards[USB_QUEUE_CARDS];  // The ones that need a longer queue.
    struct card_watch watch;
    struct usb_queue_size old;
    enum usb_queue_level level;
    uint32_t card;  // 0 until the card runs the way it will stay.
    uint32_t number;
    uint32_t cycle;
    uint32_t sink_rate;
    bool known, usb, asked, eligible, changed;
    bool late;  // Set this once the game can play. From then on, the stream may have moved from another card.
    unsigned asking;  // Checks left before asking a card that the stream moved to, or 0.
    unsigned reopening;  // Checks left for the card to start again, or 0.
    int sync;
};

static inline uint32_t usb_queue_id(const struct spa_dict *props, const char *key) {
    const char *text = props ? spa_dict_lookup(props, key) : NULL;
    return text ? (uint32_t)strtoul(text, NULL, 10) : PW_ID_ANY;
}

// A number to recognize the same card by later. FNV-1a.
static inline uint32_t usb_queue_card_number(const char *name) {
    uint32_t number = 2166136261u;
    for (; name && *name; ++name) {
        number = (number ^ (unsigned char)*name) * 16777619u;
    }
    return number ? number : 1u;
}

static inline struct usb_queue_card *usb_queue_card(struct usb_queue *q, uint32_t card) {
    for (unsigned i = 0; i < USB_QUEUE_CARDS; ++i) {
        if (!q->cards[i].card || q->cards[i].card == card) {
            return &q->cards[i];
        }
    }
    return NULL;
}

static inline void usb_queue_remember(struct usb_queue *q, uint32_t card, enum usb_queue_level level) {
    struct usb_queue_card *known = usb_queue_card(q, card);
    if (known) {
        *known = (struct usb_queue_card){ .card = card, .level = level };
    }
}

static inline void usb_queue_done(struct usb_queue *q) {
    q->reopening = 0;
    q->card = q->sink && q->usb ? q->number : 0;
    if (q->settled) {
        q->settled(q->data);
    }
}

// PipeWire reads the new values when it opens the card, so make it close the card. Streams on it carry on by themselves.
static inline void usb_queue_set(struct usb_queue *q, struct usb_queue_size size) {
    uint8_t bytes[512];
    struct spa_pod_builder b = SPA_POD_BUILDER_INIT(bytes, sizeof(bytes));
    struct spa_pod_frame object, list;
    spa_pod_builder_push_object(&b, &object, SPA_TYPE_OBJECT_Props, SPA_PARAM_Props);
    spa_pod_builder_prop(&b, SPA_PROP_params, 0);
    spa_pod_builder_push_struct(&b, &list);
    spa_pod_builder_string(&b, USB_QUEUE_PERIOD);
    spa_pod_builder_int(&b, (int32_t)size.period);
    spa_pod_builder_string(&b, USB_QUEUE_COUNT);
    spa_pod_builder_int(&b, (int32_t)size.count);
    spa_pod_builder_pop(&b, &list);
    const struct spa_pod *props = spa_pod_builder_pop(&b, &object);
    pw_node_set_param(q->sink, SPA_PARAM_Props, 0, props);
    pw_node_send_command(q->sink, &SPA_NODE_COMMAND_INIT(SPA_NODE_COMMAND_Suspend));
}

static inline void usb_queue_reopen(struct usb_queue *q, struct usb_queue_size size) {
    q->reopening = USB_QUEUE_CHECKS;
    card_watch_forget(&q->watch);
    usb_queue_set(q, size);
}

static inline bool usb_queue_linked(const struct usb_queue *q) {
    for (unsigned i = 0; i < USB_QUEUE_LINKS; ++i) {
        if (q->links[i].id && q->links[i].node == q->sink_id) {
            return true;
        }
    }
    return false;
}

static inline void usb_queue_leave(struct usb_queue *q) {
    if (!q->sink) {
        return;
    }
    if (q->changed) {
        usb_queue_set(q, q->old);
    }
    spa_hook_remove(&q->sink_listener);
    pw_proxy_destroy((struct pw_proxy *)q->sink);
    q->sink = NULL;
    q->sink_id = PW_ID_ANY;
    q->known = q->usb = q->asked = q->changed = false;
    q->reopening = q->asking = 0;
    q->card = 0;
    q->watch = (struct card_watch){0};
}

static inline void usb_queue_ask(struct usb_queue *q) {
    q->asked = true;
    q->eligible = false;
    q->sink_rate = 0;
    q->old = (struct usb_queue_size){0};
    if (q->usb) {
        pw_node_enum_params(q->sink, 0, SPA_PARAM_Props, 0, UINT32_MAX, NULL);
        pw_node_enum_params(q->sink, 0, SPA_PARAM_Format, 0, UINT32_MAX, NULL);
    }
    q->sync = pw_core_sync(q->core, PW_ID_CORE, 0);
}

static inline void usb_queue_sink_info(void *data, const struct pw_node_info *info) {
    struct usb_queue *q = data;
    if (info->state != PW_NODE_STATE_RUNNING) {
        card_watch_forget(&q->watch);
    }
    if (q->reopening && (info->change_mask & PW_NODE_CHANGE_MASK_STATE) && info->state == PW_NODE_STATE_RUNNING) {
        usb_queue_done(q);
    }
    if (!q->known && info->props) {
        const char *api = spa_dict_lookup(info->props, PW_KEY_DEVICE_API);
        const char *bus = spa_dict_lookup(info->props, PW_KEY_DEVICE_BUS);
        const char *pro = spa_dict_lookup(info->props, "device.profile.pro");  // Shares its timing with other nodes.
        q->known = true;
        q->usb = api && !strcmp(api, "alsa") && bus && !strcmp(bus, "usb") && !(pro && spa_atob(pro));
        q->number = usb_queue_card_number(spa_dict_lookup(info->props, PW_KEY_NODE_NAME));
        const uint32_t card = usb_queue_id(info->props, "alsa.card");
        const uint32_t device = usb_queue_id(info->props, "alsa.device");
        const uint32_t subdevice = usb_queue_id(info->props, "alsa.subdevice");
        if (card != PW_ID_ANY && device != PW_ID_ANY) {
            card_watch_start(&q->watch, card, device, subdevice != PW_ID_ANY ? subdevice : 0);
        }
        if (!q->usb) {
            usb_queue_ask(q);
        }
    }
    // Its rate is only known once it runs, and the stream needs a moment to get the new cycle.
    if (info->state != PW_NODE_STATE_RUNNING) {
        q->asking = 0;
    } else if (q->usb && !q->asked && !q->asking) {
        if (q->late) {
            q->asking = USB_QUEUE_CHECKS / 2u;
        } else {
            usb_queue_ask(q);
        }
    }
}

static inline void usb_queue_sink_param(void *data, int seq, uint32_t id, uint32_t index, uint32_t next,
                                        const struct spa_pod *param) {
    (void)seq;
    (void)index;
    (void)next;
    struct usb_queue *q = data;
    struct spa_audio_info_raw format = {0};
    if (id == SPA_PARAM_Format && param && spa_format_audio_raw_parse(param, &format) >= 0) {
        q->sink_rate = format.rate;
    }
    if (id != SPA_PARAM_Props || !param || q->changed) {
        return;
    }
    const struct spa_pod_prop *prop = spa_pod_find_prop(param, NULL, SPA_PROP_params);
    if (!prop || !spa_pod_is_struct(&prop->value)) {
        return;
    }
    const struct spa_pod *item;
    const char *key = NULL;
    SPA_POD_STRUCT_FOREACH(&prop->value, item) {
        if (!key) {
            if (spa_pod_get_string(item, &key) < 0) {
                return;
            }
            continue;
        }
        int32_t number;
        bool off;
        if (strcmp(key, USB_QUEUE_PERIOD) == 0 && spa_pod_get_int(item, &number) == 0) {
            q->old.period = (uint32_t)SPA_MAX(number, 0);
            q->eligible = true;
        } else if (strcmp(key, USB_QUEUE_COUNT) == 0 && spa_pod_get_int(item, &number) == 0) {
            q->old.count = (uint32_t)SPA_MAX(number, 0);
        } else if (strcmp(key, "api.alsa.disable-tsched") == 0 && spa_pod_get_bool(item, &off) == 0) {
            q->old.fixed = off;
        }
        key = NULL;
    }
}

static const struct pw_node_events usb_queue_sink_events = {
    PW_VERSION_NODE_EVENTS,
    .info = usb_queue_sink_info,
    .param = usb_queue_sink_param,
};

// Look at the next node the stream is linked to. Only one card can be in use at a time.
static inline bool usb_queue_next(struct usb_queue *q) {
    for (unsigned i = 0; i < USB_QUEUE_LINKS && !q->sink; ++i) {
        if (!q->links[i].id || q->links[i].skip) {
            continue;
        }
        q->sink = pw_registry_bind(q->registry, q->links[i].node, PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, 0);
        if (q->sink) {
            q->sink_id = q->links[i].node;
            pw_node_add_listener(q->sink, &q->sink_listener, &usb_queue_sink_events, q);
        }
    }
    return q->sink != NULL;
}

static inline void usb_queue_core_done(void *data, uint32_t id, int seq) {
    struct usb_queue *q = data;
    if (id != PW_ID_CORE || seq != q->sync || !q->sink || !q->asked || q->changed) {
        return;
    }
    if (!q->usb) {
        for (unsigned i = 0; i < USB_QUEUE_LINKS; ++i) {
            q->links[i].skip = q->links[i].skip || q->links[i].node == q->sink_id;
        }
        usb_queue_leave(q);
        if (!usb_queue_next(q)) {
            usb_queue_done(q);
        }
        return;
    }
    // PipeWire counts these in frames of the card, which can run at another rate than the rest.
    q->cycle = usb_queue_cycle(q->quantum, q->latency_rate, pcm_load(q->frames), q->rate, q->sink_rate);
    const struct usb_queue_card *known = usb_queue_card(q, q->number);
    q->level = known ? known->level : USB_QUEUE_SHORT;
    if (!q->eligible || !q->sink_rate) {
        q->level = USB_QUEUE_UNTOUCHED;
    }
    const struct usb_queue_size size = usb_queue_size_at(&q->level, q->cycle, q->old);
    if (q->level == USB_QUEUE_UNTOUCHED) {
        usb_queue_done(q);
        return;
    }
    q->changed = true;
    usb_queue_reopen(q, size);
    fprintf(stderr, "spice2tux-pipewire: opened the USB sound card with %u short periods\n", size.count);
}

// Give the card a longer queue, because it keeps running dry. The sound stops for a moment.
static inline void usb_queue_lengthen(struct usb_queue *q) {
    if (!q->card || !q->changed || q->reopening) {
        return;
    }
    ++q->level;
    const struct usb_queue_size size = usb_queue_size_at(&q->level, q->cycle, q->old);
    usb_queue_remember(q, q->number, q->level);
    q->changed = q->level != USB_QUEUE_UNTOUCHED;
    usb_queue_reopen(q, size);
    fputs("spice2tux-pipewire: the USB sound card kept running dry, so it gets a longer queue\n", stderr);
}

static const struct pw_core_events usb_queue_core_events = {
    PW_VERSION_CORE_EVENTS,
    .done = usb_queue_core_done,
};

static inline void usb_queue_global(void *data, uint32_t id, uint32_t permissions, const char *type, uint32_t version,
                                    const struct spa_dict *props) {
    (void)permissions;
    (void)version;
    struct usb_queue *q = data;
    if (strcmp(type, PW_TYPE_INTERFACE_Link) != 0 || usb_queue_id(props, PW_KEY_LINK_OUTPUT_NODE) != q->stream_id) {
        return;
    }
    const uint32_t sink = usb_queue_id(props, PW_KEY_LINK_INPUT_NODE);
    if (sink == PW_ID_ANY) {
        return;
    }
    struct usb_queue_link link = { .id = id, .node = sink };
    struct usb_queue_link *slot = NULL;
    for (unsigned i = 0; i < USB_QUEUE_LINKS; ++i) {
        if (!q->links[i].id) {
            slot = &q->links[i];
        } else if (q->links[i].node == sink) {
            link.skip = q->links[i].skip;
        }
    }
    if (slot) {
        *slot = link;
        usb_queue_next(q);
    }
}

static inline void usb_queue_global_remove(void *data, uint32_t id) {
    struct usb_queue *q = data;
    if (q->sink && id == q->sink_id) {
        q->changed = false;  // Unplugged.
    }
    for (unsigned i = 0; i < USB_QUEUE_LINKS; ++i) {
        if (q->links[i].id && (q->links[i].id == id || q->links[i].node == id)) {
            q->links[i].id = 0;
        }
    }
    if (q->sink && !usb_queue_linked(q)) {
        usb_queue_leave(q);
        usb_queue_next(q);
    }
}

static const struct pw_registry_events usb_queue_registry_events = {
    PW_VERSION_REGISTRY_EVENTS,
    .global = usb_queue_global,
    .global_remove = usb_queue_global_remove,
};

// Call this a few times a second. A card that doesn't start again may not like the new size, or another program took
// it in the meantime.
static inline void usb_queue_check(struct usb_queue *q) {
    if (q->asking && !--q->asking) {
        usb_queue_ask(q);
    }
    if (!q->reopening || --q->reopening) {
        return;
    }
    if (q->changed) {
        fputs("spice2tux-pipewire: the USB sound card didn't start again, so it gets its old settings back\n", stderr);
        usb_queue_set(q, q->old);
        q->changed = false;
        q->level = USB_QUEUE_UNTOUCHED;
        usb_queue_remember(q, q->number, q->level);
        usb_queue_done(q);
    }
    // PipeWire only tries to open it again when something changes.
    pw_stream_set_active(q->stream, false);
    pw_stream_set_active(q->stream, true);
    q->reopening = USB_QUEUE_CHECKS;
}

static inline bool usb_queue_start(struct usb_queue *q) {
    q->core = pw_stream_get_core(q->stream);
    q->stream_id = pw_stream_get_node_id(q->stream);
    q->sink_id = PW_ID_ANY;
    q->registry = pw_core_get_registry(q->core, PW_VERSION_REGISTRY, 0);
    if (!q->registry) {
        return false;
    }
    pw_core_add_listener(q->core, &q->core_listener, &usb_queue_core_events, q);
    pw_registry_add_listener(q->registry, &q->registry_listener, &usb_queue_registry_events, q);
    return true;
}

// Call this a few times a second. Returns whether the card ran dry.
static inline bool usb_queue_gap(struct usb_queue *q) {
    return q->card && !q->reopening && card_watch_look(&q->watch);
}

// Returns whether something was put back, which takes one more round trip to the server.
static inline bool usb_queue_stop(struct usb_queue *q) {
    if (!q->registry) {
        return false;
    }
    const bool changed = q->changed || q->reopening;
    q->settled = NULL;
    usb_queue_leave(q);
    spa_hook_remove(&q->registry_listener);
    spa_hook_remove(&q->core_listener);
    pw_proxy_destroy((struct pw_proxy *)q->registry);
    q->registry = NULL;
    return changed;
}
