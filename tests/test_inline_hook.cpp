#include <cassert>
#include <cstdint>
#include <cstring>
#include <iostream>

#include "inline_hook.h"

int main() {
    // Wine 11.23 mf.dll!MFEnumDeviceSources:
    //   57 56 53 48 83 ec 60  (push rdi; push rsi; push rbx; sub rsp, 0x60)
    {
        const uint8_t code[] = {0x57, 0x56, 0x53, 0x48, 0x83, 0xEC, 0x60, 0x48, 0x89, 0xCB};
        uint8_t tramp[64]{};
        size_t copied = cam_hook::build_trampoline(code, 0x180003d00ULL, tramp, 0x180050010ULL, 5, 48);
        assert(copied == 7);
        assert(std::memcmp(tramp, code, 7) == 0);
        assert(tramp[7] == 0xFF && tramp[8] == 0x25);
        uint64_t ret = 0;
        std::memcpy(&ret, tramp + 13, 8);
        assert(ret == 0x180003d07ULL);
    }

    // Proton-cachyos-slr mf.dll!MFEnumDeviceSources:
    //   55 41 54 57 56 53 48 83 ec 50  (push rbp; push r12; push rdi; push rsi; push rbx; sub rsp, 0x50)
    {
        const uint8_t code[] = {0x55, 0x41, 0x54, 0x57, 0x56, 0x53, 0x48, 0x83, 0xEC, 0x50};
        uint8_t tramp[64]{};
        size_t copied = cam_hook::build_trampoline(code, 0x180003a70ULL, tramp, 0x180040010ULL, 5, 48);
        assert(copied == 5);  // 55 (1) + 41 54 (2) + 57 (1) + 56 (1) = 5 bytes
        assert(std::memcmp(tramp, code, 5) == 0);
        uint64_t ret = 0;
        std::memcpy(&ret, tramp + 11, 8);
        assert(ret == 0x180003a75ULL);
    }

    // RIP-relative lea rax, [rip + 0x1000]: 48 8d 05 00 10 00 00 (7 bytes)
    {
        const uint8_t code[] = {0x48, 0x8D, 0x05, 0x00, 0x10, 0x00, 0x00, 0xC3};
        uint8_t tramp[64]{};
        uintptr_t src_addr = 0x180010000ULL;
        uintptr_t tramp_addr = 0x180020000ULL;
        size_t copied = cam_hook::build_trampoline(code, src_addr, tramp, tramp_addr, 5, 48);
        assert(copied == 7);
        int32_t new_disp = 0;
        std::memcpy(&new_disp, tramp + 3, 4);
        // Original target: src_addr + 7 + 0x1000 = 0x180011007
        // New target: tramp_addr + 7 + new_disp must equal 0x180011007
        assert(static_cast<int64_t>(tramp_addr + 7) + new_disp == static_cast<int64_t>(src_addr + 7 + 0x1000));
    }

    // Direct call rel32: e8 20 00 00 00
    {
        const uint8_t code[] = {0xE8, 0x20, 0x00, 0x00, 0x00, 0x90};
        uint8_t tramp[64]{};
        uintptr_t src_addr = 0x180010000ULL;
        uintptr_t tramp_addr = 0x180015000ULL;
        size_t copied = cam_hook::build_trampoline(code, src_addr, tramp, tramp_addr, 5, 48);
        assert(copied == 5);
        int32_t new_disp = 0;
        std::memcpy(&new_disp, tramp + 1, 4);
        assert(static_cast<int64_t>(tramp_addr + 5) + new_disp == static_cast<int64_t>(src_addr + 5 + 0x20));
    }

    // Short branch inside first 5 bytes must be rejected safely.
    {
        const uint8_t code[] = {0x55, 0xEB, 0x10, 0x90, 0x90, 0x90};
        uint8_t tramp[64]{};
        assert(cam_hook::build_trampoline(code, 0x180010000ULL, tramp, 0x180020000ULL, 5, 48) == 0);
    }

    // MSVC-style hotpatch / mov [rsp+8], rbx prologue: 48 89 5c 24 08 (5 bytes)
    {
        const uint8_t code[] = {0x48, 0x89, 0x5C, 0x24, 0x08, 0x57};
        uint8_t tramp[64]{};
        size_t copied = cam_hook::build_trampoline(code, 0x180010000ULL, tramp, 0x180020000ULL, 5, 48);
        assert(copied == 5);
        assert(std::memcmp(tramp, code, 5) == 0);
    }

    std::cout << "test_inline_hook passed\n";
    return 0;
}
