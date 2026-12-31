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

// Wine always says it knows nothing about the reader, which would make every wait return at once.
static void test_waiting(void *lib) {
    pcsc_status_fn wait = dlsym(RTLD_DEFAULT, "SCardGetStatusChange");
    pcsc_release_fn release = dlsym(RTLD_DEFAULT, "SCardReleaseContext");
    pcsc_dword *event = dlsym(lib, "mock_event"), *known = dlsym(lib, "mock_known");
    pcsc_long *failure = dlsym(lib, "mock_status");
    assert(wait && release && event && known && failure);
    assert(wait != dlsym(lib, "SCardGetStatusChange") && release != dlsym(lib, "SCardReleaseContext"));

    const pcsc_dword empty = 0x10010, present = 0x20020;
    pcsc_reader_state state = {.reader = "ACS ACR122U 00 00"};
    *event = empty;
    assert(wait(1, 100, &state, 1) == SCARD_S_SUCCESS && *known == 0);
    assert(state.event_state == (empty | SCARD_STATE_CHANGED));
    state.current_state = 0;
    assert(wait(1, 100, &state, 1) == SCARD_E_TIMEOUT && *known == empty);
    *event = present;
    state.current_state = 0;
    assert(wait(1, 100, &state, 1) == SCARD_S_SUCCESS && *known == empty);
    assert(state.event_state == (present | SCARD_STATE_CHANGED));

    // Leave a caller alone that does say what it knows, or only wants the state as it is now.
    state.current_state = empty;
    assert(wait(1, 100, &state, 1) == SCARD_S_SUCCESS && *known == empty);
    state.current_state = 0;
    assert(wait(1, 0, &state, 1) == SCARD_S_SUCCESS && *known == 0);

    // Other readers and connections start from nothing, and so does one that failed or was closed.
    pcsc_reader_state other = {.reader = "Sony"};
    assert(wait(1, 100, &other, 1) == SCARD_S_SUCCESS && *known == 0);
    assert(wait(2, 100, &state, 1) == SCARD_S_SUCCESS && *known == 0);
    *failure = SCARD_E_NO_SERVICE;
    state.current_state = 0;
    assert(wait(2, 100, &state, 1) == SCARD_E_NO_SERVICE && *known == present);
    *failure = SCARD_S_SUCCESS;
    state.current_state = 0;
    assert(wait(2, 100, &state, 1) == SCARD_S_SUCCESS && *known == 0);
    assert(release(1) == SCARD_S_SUCCESS);
    state.current_state = 0;
    assert(wait(1, 100, &state, 1) == SCARD_S_SUCCESS && *known == 0);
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
