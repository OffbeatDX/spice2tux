// Test-only libpcsclite. Use the groups multi-string as the raw reader list.
#include <assert.h>
#include <stdlib.h>

#include "pcsc_filter.h"

char *mock_allocation;
int mock_hotplug;  // How many size queries are one byte short, like when a reader is plugged in right after.

pcsc_long SCardListReaders(pcsc_long context, const char *groups, char *readers, pcsc_dword *length) {
    if (!length) return SCARD_E_INVALID_PARAMETER;
    if (!context) return SCARD_E_NO_SERVICE;
    if (!groups) {
        *length = 0;
        return SCARD_E_NO_READERS_AVAILABLE;
    }

    const char *end = groups;
    while (*end) end += strlen(end) + 1;
    pcsc_dword size = (pcsc_dword)(end - groups) + 1;
    if (readers) {
        if (*length == SCARD_AUTOALLOCATE) {
            assert(!mock_allocation);
            mock_allocation = malloc(size);
            assert(mock_allocation);
            *(char **)readers = mock_allocation;
            readers = mock_allocation;
        } else if (*length < size) {
            *length = size;
            return SCARD_E_INSUFFICIENT_BUFFER;
        }
        memcpy(readers, groups, size);
    }
    *length = !readers && mock_hotplug > 0 ? size - 1 : size;
    if (!readers && mock_hotplug > 0) --mock_hotplug;
    return SCARD_S_SUCCESS;
}

pcsc_long SCardFreeMemory(pcsc_long context, const void *ptr) {
    assert(context && ptr && ptr == mock_allocation);
    free(mock_allocation);
    mock_allocation = NULL;
    return SCARD_S_SUCCESS;
}

pcsc_dword mock_event;  // What the reader reports now.
pcsc_dword mock_known;  // The state the last caller said it knew.
pcsc_long mock_status;

pcsc_long SCardGetStatusChange(pcsc_long context, pcsc_dword timeout, pcsc_reader_state *states, pcsc_dword count) {
    (void)timeout;
    assert(context && count == 1);
    mock_known = states->current_state;
    if (mock_status) return mock_status;
    if (states->current_state == mock_event) return SCARD_E_TIMEOUT;
    states->event_state = mock_event | SCARD_STATE_CHANGED;
    return SCARD_S_SUCCESS;
}

pcsc_long SCardReleaseContext(pcsc_long context) {
    return context ? SCARD_S_SUCCESS : SCARD_E_NO_SERVICE;
}
