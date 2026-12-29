#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <threads.h>

#include "pcsc_filter.h"

pcsc_long SCardListReaders(pcsc_long context, const char *groups, char *readers, pcsc_dword *length);

static once_flag resolved = ONCE_FLAG_INIT;
static pcsc_list_fn real_list;
static pcsc_free_fn real_free;

static void resolve_pcsc(void) {
    real_list = dlsym(RTLD_NEXT, "SCardListReaders");
    real_free = dlsym(RTLD_NEXT, "SCardFreeMemory");

    // Wine loads winscard.so with RTLD_LOCAL, so its dependencies can be
    // invisible to RTLD_NEXT. Keep one reference for the cached functions.
    if (!real_list || real_list == SCardListReaders || !real_free) {
        void *lib = dlopen("libpcsclite.so.1", RTLD_LAZY | RTLD_NOLOAD);
        if (!lib) lib = dlopen("libpcsclite.so.1", RTLD_LAZY | RTLD_LOCAL);
        if (lib) {
            if (!real_list || real_list == SCardListReaders)
                real_list = dlsym(lib, "SCardListReaders");
            if (!real_free) real_free = dlsym(lib, "SCardFreeMemory");
        }
    }
    if (real_list == SCardListReaders) real_list = NULL;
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
