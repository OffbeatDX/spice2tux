#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <threads.h>

#include "pcsc_filter.h"

pcsc_long SCardListReaders(pcsc_long context, const char *groups, char *readers, pcsc_dword *length);
pcsc_long SCardGetStatusChange(pcsc_long context, pcsc_dword timeout, pcsc_reader_state *states, pcsc_dword count);
pcsc_long SCardReleaseContext(pcsc_long context);

static once_flag resolved = ONCE_FLAG_INIT;
static pcsc_list_fn real_list;
static pcsc_free_fn real_free;
static pcsc_status_fn real_status;
static pcsc_release_fn real_release;

// The real function, skipping our own copy of it.
static void *resolve(const char *name, const void *own) {
    static void *lib;
    void *fn = dlsym(RTLD_NEXT, name);
    if (fn && fn != own) return fn;

    // Wine loads winscard.so with RTLD_LOCAL, so its dependencies can be
    // invisible to RTLD_NEXT. Keep one reference for the cached functions.
    if (!lib) lib = dlopen("libpcsclite.so.1", RTLD_LAZY | RTLD_NOLOAD);
    if (!lib) lib = dlopen("libpcsclite.so.1", RTLD_LAZY | RTLD_LOCAL);
    fn = lib ? dlsym(lib, name) : NULL;
    return fn == own ? NULL : fn;
}

static void resolve_pcsc(void) {
    real_list = resolve("SCardListReaders", SCardListReaders);
    real_free = resolve("SCardFreeMemory", NULL);
    real_status = resolve("SCardGetStatusChange", SCardGetStatusChange);
    real_release = resolve("SCardReleaseContext", SCardReleaseContext);
}

pcsc_long SCardListReaders(pcsc_long context, const char *groups, char *readers, pcsc_dword *length) {
    call_once(&resolved, resolve_pcsc);
    if (!real_list) return SCARD_E_NO_SERVICE;
    const char *allow = getenv("SPICE2TUX_ALLOW_YUBIKEY");
    if (allow && *allow && strcmp(allow, "0") != 0)
        return real_list(context, groups, readers, length);
    if (!length) return SCARD_E_INVALID_PARAMETER;

    bool automatic = readers && *length == SCARD_AUTOALLOCATE;
    char *buf = NULL;
    pcsc_dword raw_len = 0;
    pcsc_long status;
    if (automatic) {
        raw_len = SCARD_AUTOALLOCATE;
        status = real_list(context, groups, (char *)&buf, &raw_len);
    } else {
        // Even a perfectly sized Wine buffer may be too small for the raw list.
        // A reader plugged in between the two calls makes the list longer again.
        for (int tries = 0; tries < 5; ++tries) {
            free(buf);
            buf = NULL;
            status = real_list(context, groups, NULL, &raw_len);
            if (status != SCARD_S_SUCCESS || !raw_len) break;
            buf = malloc(raw_len);
            if (!buf) return SCARD_E_NO_MEMORY;
            status = real_list(context, groups, buf, &raw_len);
            if (status != SCARD_E_INSUFFICIENT_BUFFER) break;
        }
    }
    if (status != SCARD_S_SUCCESS) {
        if (!automatic) free(buf);
        if (status == SCARD_E_NO_READERS_AVAILABLE) *length = 0;
        if (status == SCARD_E_INSUFFICIENT_BUFFER) *length = raw_len;
        return status;
    }

    size_t filtered = buf ? filter_readers(buf, raw_len) : 0;
    if (automatic) {
        if (!filtered && buf && real_free) real_free(context, buf);
        *(char **)readers = filtered ? buf : NULL;
    } else {
        if (readers && filtered) {
            if (*length < filtered) status = SCARD_E_INSUFFICIENT_BUFFER;
            else memcpy(readers, buf, filtered);
        }
        free(buf);
    }
    *length = filtered;
    return filtered ? status : SCARD_E_NO_READERS_AVAILABLE;
}

// Wine doesn't pass on dwCurrentState, so waiting for a card returns at once every time. spice2x then only
// looks every 25 ms or so. Some readers show a card for about 100 ms at a time and only answer a read that
// starts right away, so most taps fail. Fill in what the last call reported, so that waiting works again.
static struct {
    pcsc_long context;
    char reader[128];
    pcsc_dword state;  // Zero if this slot is free.
} seen[16];
static unsigned next_seen;
static unsigned released;  // How many contexts were closed.
static bool wine_is_fixed;
static mtx_t seen_lock;
static once_flag seen_ready = ONCE_FLAG_INIT;

static void init_seen(void) { mtx_init(&seen_lock, mtx_plain); }

static int find_seen(pcsc_long context, const char *reader) {
    for (int i = 0; reader && i < 16; ++i)
        if (seen[i].state && seen[i].context == context && !strcmp(seen[i].reader, reader)) return i;
    return -1;
}

static void remember(pcsc_long context, const char *reader, pcsc_dword state) {
    if (!reader || strlen(reader) >= sizeof(seen->reader)) return;
    int slot = find_seen(context, reader);
    for (int i = 0; slot < 0 && i < 16; ++i)
        if (!seen[i].state) slot = i;
    if (slot < 0) slot = (int)(next_seen++ % 16);
    seen[slot].context = context;
    strcpy(seen[slot].reader, reader);
    seen[slot].state = state;
}

static void forget_context(pcsc_long context) {
    for (int i = 0; i < 16; ++i)
        if (seen[i].context == context) seen[i].state = 0;
}

pcsc_long SCardGetStatusChange(pcsc_long context, pcsc_dword timeout, pcsc_reader_state *states, pcsc_dword count) {
    call_once(&resolved, resolve_pcsc);
    if (!real_status) return SCARD_E_NO_SERVICE;
    if (!states) return real_status(context, timeout, states, count);
    call_once(&seen_ready, init_seen);

    mtx_lock(&seen_lock);
    unsigned before = released;
    // A Wine that does pass the state on needs no help, and a zero from it is meant.
    for (pcsc_dword i = 0; i < count; ++i)
        if (states[i].current_state) wine_is_fixed = true;
    bool help = !wine_is_fixed;
    // Without a timeout, the caller wants the state as it is now.
    for (pcsc_dword i = 0; help && timeout && i < count; ++i) {
        int known = find_seen(context, states[i].reader);
        if (known >= 0) states[i].current_state = seen[known].state;
    }
    mtx_unlock(&seen_lock);

    pcsc_long status = real_status(context, timeout, states, count);
    if (!help || status == SCARD_E_TIMEOUT) return status;

    mtx_lock(&seen_lock);
    // If any context was closed meanwhile, it may have been this one. Forgetting is always safe: the next
    // wait returns right away with the state as it is then.
    if (status != SCARD_S_SUCCESS || before != released) forget_context(context);
    else for (pcsc_dword i = 0; i < count; ++i)
        remember(context, states[i].reader, states[i].event_state & ~SCARD_STATE_CHANGED);
    mtx_unlock(&seen_lock);
    return status;
}

pcsc_long SCardReleaseContext(pcsc_long context) {
    call_once(&resolved, resolve_pcsc);
    if (!real_release) return SCARD_E_NO_SERVICE;
    call_once(&seen_ready, init_seen);
    // Forget it only now, because a wait on this context can still finish until it's closed.
    pcsc_long status = real_release(context);
    mtx_lock(&seen_lock);
    forget_context(context);
    ++released;
    mtx_unlock(&seen_lock);
    return status;
}
