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
    dlclose(lib);
    return 0;
}
