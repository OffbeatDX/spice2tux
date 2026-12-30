#pragma once

// Shortens a USB sound card's queue while a game plays.
//
// Linux hands a USB sound card up to 12 transfers ahead of time, one per ALSA period, and never more than the ALSA
// buffer holds. PipeWire asks for the largest buffer it can get, so every sound waits behind all 12: 4 ms with
// 16-frame periods, and up to 18 ms if a desktop app opened the card with long ones. A short buffer cuts that wait.
//
// Other apps still play meanwhile, because PipeWire keeps its cycle below half of the card's buffer. The old values
// are put back when the game's stream moves to another card or ends.
#include <pipewire/pipewire.h>
#include <spa/param/props.h>
#include <spa/pod/builder.h>
#include <spa/pod/iter.h>

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "usb_queue_size.h"

#define USB_QUEUE_LINKS 8
#define USB_QUEUE_CHECKS 4

struct usb_queue {
    struct pw_core *core;
    struct pw_registry *registry;
    struct pw_node *sink;
    struct spa_hook core_listener, registry_listener, sink_listener;
    void (*settled)(void *data);  // The card runs the way it will stay. Called for every card the stream moves to.
    void *data;
    uint32_t cycle;  // Frames per cycle at the card's rate.
    uint32_t stream_id;
    uint32_t sink_id;
    uint32_t links[USB_QUEUE_LINKS];  // From the stream to the card, one per channel.
    struct usb_queue_size old;
    bool asked, eligible, changed;
    unsigned reopening;  // Checks left for the card to start again, or 0.
    int sync;
};

static inline void usb_queue_done(struct usb_queue *q) {
    q->reopening = 0;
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

// Replace a link in the list, where 0 stands for none.
static inline bool usb_queue_link(struct usb_queue *q, uint32_t old, uint32_t new) {
    for (unsigned i = 0; i < USB_QUEUE_LINKS; ++i) {
        if (q->links[i] == old) {
            q->links[i] = new;
            return true;
        }
    }
    return false;
}

static inline bool usb_queue_linked(const struct usb_queue *q) {
    for (unsigned i = 0; i < USB_QUEUE_LINKS; ++i) {
        if (q->links[i]) {
            return true;
        }
    }
    return false;
}

static inline void usb_queue_leave(struct usb_queue *q) {
    memset(q->links, 0, sizeof(q->links));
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
    q->asked = q->eligible = q->changed = false;
    q->reopening = 0;
}

static inline void usb_queue_sink_info(void *data, const struct pw_node_info *info) {
    struct usb_queue *q = data;
    if (q->reopening && (info->change_mask & PW_NODE_CHANGE_MASK_STATE) && info->state == PW_NODE_STATE_RUNNING) {
        usb_queue_done(q);
    }
    if (q->asked || !info->props) {
        return;
    }
    q->asked = true;
    const char *api = spa_dict_lookup(info->props, PW_KEY_DEVICE_API);
    const char *bus = spa_dict_lookup(info->props, PW_KEY_DEVICE_BUS);
    const char *pro = spa_dict_lookup(info->props, "device.profile.pro");  // Shares its timing with other nodes.
    if (!api || strcmp(api, "alsa") != 0 || !bus || strcmp(bus, "usb") != 0 || (pro && spa_atob(pro))) {
        usb_queue_done(q);
        return;
    }
    q->old = (struct usb_queue_size){0};
    pw_node_enum_params(q->sink, 0, SPA_PARAM_Props, 0, UINT32_MAX, NULL);
    q->sync = pw_core_sync(q->core, PW_ID_CORE, 0);
}

static inline void usb_queue_sink_param(void *data, int seq, uint32_t id, uint32_t index, uint32_t next,
                                        const struct spa_pod *param) {
    (void)seq;
    (void)index;
    (void)next;
    struct usb_queue *q = data;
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

static inline void usb_queue_core_done(void *data, uint32_t id, int seq) {
    struct usb_queue *q = data;
    if (id != PW_ID_CORE || seq != q->sync || !q->sink || !q->asked || q->changed) {
        return;
    }
    const struct usb_queue_size size = usb_queue_size(q->cycle, q->old);
    if (!q->eligible || (size.period == q->old.period && size.count == q->old.count)) {
        usb_queue_done(q);
        return;
    }
    q->changed = true;
    q->reopening = USB_QUEUE_CHECKS;
    usb_queue_set(q, size);
    fprintf(stderr, "spice2tux-pipewire: opened the USB sound card with %u short periods\n", size.count);
}

static const struct pw_core_events usb_queue_core_events = {
    PW_VERSION_CORE_EVENTS,
    .done = usb_queue_core_done,
};

static inline uint32_t usb_queue_id(const struct spa_dict *props, const char *key) {
    const char *text = props ? spa_dict_lookup(props, key) : NULL;
    return text ? (uint32_t)strtoul(text, NULL, 10) : PW_ID_ANY;
}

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
    if (q->sink && sink == q->sink_id) {
        usb_queue_link(q, 0, id);
        return;
    }
    usb_queue_leave(q);
    usb_queue_link(q, 0, id);
    q->sink = pw_registry_bind(q->registry, sink, PW_TYPE_INTERFACE_Node, PW_VERSION_NODE, 0);
    if (q->sink) {
        q->sink_id = sink;
        pw_node_add_listener(q->sink, &q->sink_listener, &usb_queue_sink_events, q);
    }
}

static inline void usb_queue_global_remove(void *data, uint32_t id) {
    struct usb_queue *q = data;
    if (q->sink && id == q->sink_id) {
        q->changed = false;  // Unplugged.
        usb_queue_leave(q);
    } else if (q->sink && usb_queue_link(q, id, 0) && !usb_queue_linked(q)) {
        usb_queue_leave(q);
    }
}

static const struct pw_registry_events usb_queue_registry_events = {
    PW_VERSION_REGISTRY_EVENTS,
    .global = usb_queue_global,
    .global_remove = usb_queue_global_remove,
};

// Call this a few times a second. A card that doesn't start again may not like the new size.
static inline void usb_queue_check(struct usb_queue *q) {
    if (q->reopening && !--q->reopening) {
        fputs("spice2tux-pipewire: the USB sound card didn't start again, so it gets its old settings back\n", stderr);
        usb_queue_set(q, q->old);
        q->changed = false;
        usb_queue_done(q);
    }
}

static inline bool usb_queue_start(struct usb_queue *q, struct pw_core *core, uint32_t stream_id) {
    q->core = core;
    q->stream_id = stream_id;
    q->sink_id = PW_ID_ANY;
    q->registry = pw_core_get_registry(core, PW_VERSION_REGISTRY, 0);
    if (!q->registry) {
        return false;
    }
    pw_core_add_listener(core, &q->core_listener, &usb_queue_core_events, q);
    pw_registry_add_listener(q->registry, &q->registry_listener, &usb_queue_registry_events, q);
    return true;
}

// Returns whether something was put back, which takes one more round trip to the server.
static inline bool usb_queue_stop(struct usb_queue *q) {
    if (!q->registry) {
        return false;
    }
    const bool changed = q->changed;
    q->settled = NULL;
    usb_queue_leave(q);
    spa_hook_remove(&q->registry_listener);
    spa_hook_remove(&q->core_listener);
    pw_proxy_destroy((struct pw_proxy *)q->registry);
    q->registry = NULL;
    return changed;
}
