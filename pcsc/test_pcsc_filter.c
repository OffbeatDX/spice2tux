#define _GNU_SOURCE
#include <assert.h>
#include <dlfcn.h>
#include <stdlib.h>

#include "pcsc_filter.h"

#define YUBIKEY "Yubico YubiKey OTP+FIDO+CCID 00 00\0"
#define ACR122U "ACS ACR122U 00 00\0"

static void test_compaction(void) {
    char mixed[] = YUBIKEY ACR122U;
    assert(filter_readers(mixed, sizeof(mixed)) == sizeof(ACR122U));
    assert(!memcmp(mixed, ACR122U, sizeof(ACR122U)));
    char only[] = YUBIKEY;
    assert(filter_readers(only, sizeof(only)) == 0);

    const char expected[] = "Sony\0" ACR122U;
    char multiple[] = "Sony\0Vendor YUBIKEY\0" ACR122U "yubico CCID\0";
    assert(filter_readers(multiple, sizeof(multiple)) == sizeof(expected));
    assert(!memcmp(multiple, expected, sizeof(expected)));
    assert(filter_readers(multiple, sizeof(expected)) == sizeof(expected));
    assert(!memcmp(multiple, expected, sizeof(expected)));
}

static void test_caller_buffer(pcsc_list_fn list) {
    pcsc_dword len = 0;
    assert(list(1, YUBIKEY ACR122U, NULL, &len) == SCARD_S_SUCCESS);
    assert(len == sizeof(ACR122U));
    char buf[sizeof(ACR122U)];
    assert(list(1, YUBIKEY ACR122U, buf, &len) == SCARD_S_SUCCESS);
    assert(len == sizeof(buf) && !memcmp(buf, ACR122U, len));

    memset(buf, '!', sizeof(buf));
    len = sizeof(buf) - 1;
    assert(list(1, YUBIKEY ACR122U, buf, &len) == SCARD_E_INSUFFICIENT_BUFFER);
    assert(len == sizeof(buf) && buf[0] == '!');
    assert(list(1, YUBIKEY, buf, &len) == SCARD_E_NO_READERS_AVAILABLE);
    assert(len == 0 && buf[0] == '!');
    assert(list(1, YUBIKEY, NULL, &len) == SCARD_E_NO_READERS_AVAILABLE);
    assert(len == 0);

    assert(list(1, ACR122U, buf, NULL) == SCARD_E_INVALID_PARAMETER);
    assert(list(1, NULL, NULL, &len) == SCARD_E_NO_READERS_AVAILABLE);
    assert(list(0, ACR122U, buf, &len) == SCARD_E_NO_SERVICE);
}

static void test_autoallocate(pcsc_list_fn list, void *lib) {
    pcsc_free_fn release = dlsym(lib, "SCardFreeMemory");
    char **allocation = dlsym(lib, "mock_allocation");
    assert(release && allocation);
    char *buf = NULL;
    pcsc_dword len = SCARD_AUTOALLOCATE;
    assert(list(1, YUBIKEY ACR122U, (char *)&buf, &len) == SCARD_S_SUCCESS);
    assert(buf && buf == *allocation && len == sizeof(ACR122U));
    assert(!memcmp(buf, ACR122U, len));
    assert(release(1, buf) == SCARD_S_SUCCESS);

    char sentinel;
    buf = &sentinel;
    len = SCARD_AUTOALLOCATE;
    assert(list(1, YUBIKEY, (char *)&buf, &len) == SCARD_E_NO_READERS_AVAILABLE);
    assert(!buf && !*allocation && len == 0);
    len = SCARD_AUTOALLOCATE;
    assert(list(0, ACR122U, (char *)&buf, &len) == SCARD_E_NO_SERVICE);
}

static void test_hotplug(pcsc_list_fn list, void *lib) {
    int *hotplug = dlsym(lib, "mock_hotplug");
    assert(hotplug);
    *hotplug = 2;
    char buf[sizeof(ACR122U)];
    pcsc_dword len = sizeof(buf);
    assert(list(1, YUBIKEY ACR122U, buf, &len) == SCARD_S_SUCCESS);
    assert(len == sizeof(buf) && !memcmp(buf, ACR122U, len) && !*hotplug);
}

static void test_opt_out(pcsc_list_fn list) {
    char buf[sizeof(YUBIKEY)];
    pcsc_dword len = sizeof(buf);
    setenv("SPICE2TUX_ALLOW_YUBIKEY", "1", 1);
    assert(list(1, YUBIKEY, buf, &len) == SCARD_S_SUCCESS);
    assert(len == sizeof(buf) && !memcmp(buf, YUBIKEY, len));
    setenv("SPICE2TUX_ALLOW_YUBIKEY", "0", 1);
    assert(list(1, YUBIKEY, buf, &len) == SCARD_E_NO_READERS_AVAILABLE);
}

static pcsc_status_fn wait_change;
static pcsc_release_fn release_context;
static pcsc_dword *event, *known;

// Wait for one reader like Wine does, which never says what the caller knows. Return what pcsc-lite was told.
static pcsc_dword told(pcsc_long context, const char *reader, pcsc_dword timeout, pcsc_long expected) {
    pcsc_reader_state state = {.reader = reader};
    assert(wait_change(context, timeout, &state, 1) == expected);
    if (expected == SCARD_S_SUCCESS) assert(state.event_state == (event[0] | SCARD_STATE_CHANGED));
    return known[0];
}

static void close_first_context(void) { assert(release_context(1) == SCARD_S_SUCCESS); }
static void close_second_context(void) { assert(release_context(2) == SCARD_S_SUCCESS); }

static void test_waiting(void *lib) {
    const char *acr = "ACS ACR122U 00 00", *sony = "Sony";
    const pcsc_dword empty = 0x10010, present = 0x20020;
    wait_change = dlsym(RTLD_DEFAULT, "SCardGetStatusChange");
    release_context = dlsym(RTLD_DEFAULT, "SCardReleaseContext");
    event = dlsym(lib, "mock_event");
    known = dlsym(lib, "mock_known");
    pcsc_long *failure = dlsym(lib, "mock_status");
    void (**during_wait)(void) = dlsym(lib, "mock_during_wait");
    assert(wait_change && release_context && event && known && failure && during_wait);
    assert(wait_change != dlsym(lib, "SCardGetStatusChange"));
    assert(release_context != dlsym(lib, "SCardReleaseContext"));

    // The first call gets the state right away. After that, only a change ends the wait.
    event[0] = empty;
    assert(told(1, acr, 100, SCARD_S_SUCCESS) == 0);
    assert(told(1, acr, 100, SCARD_E_TIMEOUT) == empty);
    event[0] = present;
    assert(told(1, acr, 100, SCARD_S_SUCCESS) == empty);
    assert(told(1, acr, 100, SCARD_E_TIMEOUT) == present);
    assert(told(1, acr, 0, SCARD_S_SUCCESS) == 0);  // Without a timeout, the caller wants the state as it is now.

    // Other readers and contexts start from nothing, and so does one that failed or was closed.
    assert(told(1, sony, 100, SCARD_S_SUCCESS) == 0);
    assert(told(2, acr, 100, SCARD_S_SUCCESS) == 0);
    *failure = SCARD_E_NO_SERVICE;
    assert(told(2, acr, 100, SCARD_E_NO_SERVICE) == present);
    *failure = SCARD_S_SUCCESS;
    assert(told(2, acr, 100, SCARD_S_SUCCESS) == 0);
    assert(release_context(2) == SCARD_S_SUCCESS);
    assert(told(2, acr, 100, SCARD_S_SUCCESS) == 0);

    // A wait that ends while its context is being closed isn't remembered for the next one with that number.
    event[0] = empty;
    *during_wait = close_first_context;
    assert(told(1, acr, 100, SCARD_S_SUCCESS) == present);
    *during_wait = NULL;
    assert(told(1, acr, 100, SCARD_S_SUCCESS) == 0);

    // If another context is closed during a wait, the state from before that wait isn't used again either.
    event[0] = present;
    *during_wait = close_second_context;
    assert(told(1, acr, 100, SCARD_S_SUCCESS) == empty);
    *during_wait = NULL;
    event[0] = empty;
    assert(told(1, acr, 100, SCARD_S_SUCCESS) == 0);

    // Contexts that come and go don't push out one that is still in use.
    for (pcsc_long context = 10; context < 50; ++context) {
        assert(told(context, acr, 100, SCARD_S_SUCCESS) == 0);
        assert(release_context(context) == SCARD_S_SUCCESS);
    }
    assert(told(1, acr, 100, SCARD_E_TIMEOUT) == empty);

    // With two readers, a change on one keeps the state of the other.
    event[1] = empty;
    pcsc_reader_state both[2] = {{.reader = acr}, {.reader = sony}};
    assert(wait_change(3, 100, both, 2) == SCARD_S_SUCCESS && !known[0] && !known[1]);
    event[1] = present;
    both[0].current_state = both[1].current_state = 0;
    assert(wait_change(3, 100, both, 2) == SCARD_S_SUCCESS && known[0] == empty && known[1] == empty);
    assert(both[0].event_state == empty && both[1].event_state == (present | SCARD_STATE_CHANGED));
    both[0].current_state = both[1].current_state = 0;
    assert(wait_change(3, 100, both, 2) == SCARD_E_TIMEOUT && known[0] == empty && known[1] == present);
    assert(wait_change(3, 100, NULL, 0) == SCARD_E_TIMEOUT);
    assert(wait_change(3, 100, NULL, 1) == SCARD_E_INVALID_PARAMETER);

    // Once Wine passes the state on by itself, a zero is meant. This lasts, so keep it at the end.
    pcsc_reader_state fixed = {.reader = acr, .current_state = present};
    assert(wait_change(1, 100, &fixed, 1) == SCARD_S_SUCCESS && known[0] == present);
    assert(told(1, acr, 100, SCARD_S_SUCCESS) == 0);
}

int main(int argc, char **argv) {
    assert(argc == 2);
    unsetenv("SPICE2TUX_ALLOW_YUBIKEY");
    test_compaction();

    // Load the mock locally like Wine, or reuse it if preloaded globally.
    void *lib = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    assert(lib);
    pcsc_list_fn list = dlsym(RTLD_DEFAULT, "SCardListReaders");
    assert(list && list != dlsym(lib, "SCardListReaders"));
    test_caller_buffer(list);
    test_autoallocate(list, lib);
    test_hotplug(list, lib);
    test_opt_out(list);
    test_waiting(lib);
    dlclose(lib);
    return 0;
}
