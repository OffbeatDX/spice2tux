#pragma once

#include <stdbool.h>
#include <string.h>

// Linux pcsc-lite ABI. Windows LONG/DWORD have different widths on x86_64.
typedef long pcsc_long;
typedef unsigned long pcsc_dword;
typedef pcsc_long (*pcsc_list_fn)(pcsc_long, const char *, char *, pcsc_dword *);
typedef pcsc_long (*pcsc_free_fn)(pcsc_long, const void *);

typedef struct {
    const char *reader;
    void *user_data;
    pcsc_dword current_state;
    pcsc_dword event_state;
    pcsc_dword atr_len;
    unsigned char atr[33];
} pcsc_reader_state;
typedef pcsc_long (*pcsc_status_fn)(pcsc_long, pcsc_dword, pcsc_reader_state *, pcsc_dword);
typedef pcsc_long (*pcsc_release_fn)(pcsc_long);

#define SCARD_STATE_CHANGED 2UL

#define SCARD_AUTOALLOCATE ((pcsc_dword)-1)
#define SCARD_S_SUCCESS 0L
#define SCARD_E_INVALID_PARAMETER ((pcsc_long)0x80100004L)
#define SCARD_E_NO_MEMORY ((pcsc_long)0x80100006L)
#define SCARD_E_INSUFFICIENT_BUFFER ((pcsc_long)0x80100008L)
#define SCARD_E_TIMEOUT ((pcsc_long)0x8010000AL)
#define SCARD_E_NO_SERVICE ((pcsc_long)0x8010001DL)
#define SCARD_E_NO_READERS_AVAILABLE ((pcsc_long)0x8010002EL)

// Match lowercase ASCII independently of the game's locale.
static inline bool contains_ascii(const char *name, const char *needle) {
    for (; *name; ++name) {
        size_t i = 0;
        while (needle[i]) {
            char c = name[i];
            if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
            if (c != needle[i]) break;
            ++i;
        }
        if (!needle[i]) return true;
    }
    return false;
}

// Compact the PC/SC multi-string in place, keeping the original allocation.
// Return the byte count including the final double NUL, or zero for no readers.
static inline size_t filter_readers(char *buf, size_t len) {
    size_t dst = 0;
    for (size_t src = 0; src < len && buf[src];) {
        const char *name = buf + src;
        const char *end = memchr(name, '\0', len - src);
        if (!end) return 0;
        size_t size = (size_t)(end - name) + 1;
        if (!contains_ascii(name, "yubikey") && !contains_ascii(name, "yubico")) {
            memmove(buf + dst, name, size);
            dst += size;
        }
        src += size;
    }
    if (!dst || dst == len) return 0;
    buf[dst] = '\0';
    return dst + 1;
}
