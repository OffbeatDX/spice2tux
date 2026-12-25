// Minimal x86-64 inline trampoline hook for patching Wine DLL exports in-place.
// Allocates a relay + trampoline within +-2 GiB of the target so only 5 bytes are
// overwritten at the function entry and any RIP-relative prologue operands can be
// relocated cleanly across Wine/Proton compiler builds.
#pragma once

#include <atomic>
#include <cstdint>
#include <cstring>

namespace cam_hook {

struct InsnInfo {
    uint8_t len = 0;
    int8_t rip_disp_off = -1;  // offset of RIP-relative disp32 in ModRM
    int8_t rel32_off = -1;     // offset of rel32 in CALL/JMP/Jcc
    bool unsafe = false;       // short branch or ret inside prologue
};

// Decode one x86-64 instruction length and relocation metadata.
// Returns len == 0 if the opcode is unsupported.
inline InsnInfo decode_x64_insn(const uint8_t *p, size_t max_len) {
    InsnInfo info{};
    size_t i = 0;
    bool has_66 = false;
    bool has_67 = false;
    bool rex_w = false;

    // Legacy prefixes
    while (i < max_len && i < 15) {
        uint8_t b = p[i];
        if (b == 0x66) {
            has_66 = true;
            i++;
        } else if (b == 0x67) {
            has_67 = true;
            i++;
        } else if (b == 0xF0 || b == 0xF2 || b == 0xF3 ||
                   b == 0x2E || b == 0x36 || b == 0x3E || b == 0x26 || b == 0x64 || b == 0x65) {
            i++;
        } else {
            break;
        }
    }
    if (has_67) return {};  // 32-bit address-size override not expected in x64 prologues

    // REX prefix
    if (i < max_len && (p[i] & 0xF0) == 0x40) {
        rex_w = (p[i] & 0x08) != 0;
        i++;
    }
    if (i >= max_len) return {};

    auto parse_modrm = [&](uint8_t &reg_out) -> bool {
        if (i >= max_len) return false;
        uint8_t modrm = p[i++];
        uint8_t mod = (modrm >> 6) & 3;
        reg_out = (modrm >> 3) & 7;
        uint8_t rm = modrm & 7;
        if (mod != 3 && rm == 4) {
            if (i >= max_len) return false;
            uint8_t sib = p[i++];
            if (mod == 0 && (sib & 7) == 5) {
                if (i + 4 > max_len) return false;
                i += 4;
                return true;
            }
        }
        if (mod == 0 && rm == 5) {
            if (i + 4 > max_len) return false;
            info.rip_disp_off = static_cast<int8_t>(i);
            i += 4;
        } else if (mod == 1) {
            if (i + 1 > max_len) return false;
            i += 1;
        } else if (mod == 2) {
            if (i + 4 > max_len) return false;
            i += 4;
        }
        return true;
    };

    uint8_t op = p[i++];
    uint8_t reg = 0;

    if (op == 0x0F) {
        if (i >= max_len) return {};
        uint8_t op2 = p[i++];
        if (op2 == 0x38) {
            if (i >= max_len) return {};
            i++;  // op3
            if (!parse_modrm(reg)) return {};
        } else if (op2 == 0x3A) {
            if (i >= max_len) return {};
            i++;  // op3
            if (!parse_modrm(reg)) return {};
            i += 1;
        } else if (op2 >= 0x80 && op2 <= 0x8F) {
            // Jcc rel32
            if (i + 4 > max_len) return {};
            info.rel32_off = static_cast<int8_t>(i);
            i += 4;
        } else if (op2 == 0xA0 || op2 == 0xA1 || op2 == 0xA2 || op2 == 0xA8 || op2 == 0xA9 ||
                   op2 == 0x05 || op2 == 0x31 || (op2 >= 0xC8 && op2 <= 0xCF)) {
            // No ModRM
        } else if (op2 == 0x70 || (op2 >= 0x71 && op2 <= 0x73) || op2 == 0xA4 || op2 == 0xAC ||
                   op2 == 0xBA || op2 == 0xC2 || (op2 >= 0xC4 && op2 <= 0xC6)) {
            if (!parse_modrm(reg)) return {};
            i += 1;
        } else if ((op2 >= 0x10 && op2 <= 0x1F) || (op2 >= 0x28 && op2 <= 0x2F) ||
                   (op2 >= 0x40 && op2 <= 0x7F) || (op2 >= 0x90 && op2 <= 0x9F) ||
                   op2 == 0xA3 || op2 == 0xA5 || op2 == 0xAB || op2 == 0xAD || op2 == 0xAF ||
                   (op2 >= 0xB0 && op2 <= 0xBF) || op2 == 0xC0 || op2 == 0xC1 ||
                   op2 >= 0xD0) {
            if (!parse_modrm(reg)) return {};
        } else {
            return {};
        }
    } else if ((op >= 0x50 && op <= 0x5F) || (op >= 0x90 && op <= 0x9F) ||
               op == 0xC9 || op == 0xCC || op == 0xF4 || op == 0xF5 || (op >= 0xF8 && op <= 0xFD) ||
               (op >= 0xA4 && op <= 0xA7) || (op >= 0xAA && op <= 0xAF)) {
        // 1-byte no operands
    } else if (op == 0xC3) {
        info.unsafe = true;
    } else if (op == 0xC2) {
        info.unsafe = true;
        i += 2;
    } else if (op == 0xEB || (op >= 0x70 && op <= 0x7F) || (op >= 0xE0 && op <= 0xE3)) {
        info.unsafe = true;
        i += 1;
    } else if (op == 0xE8 || op == 0xE9) {
        if (i + 4 > max_len) return {};
        info.rel32_off = static_cast<int8_t>(i);
        i += 4;
    } else if (op == 0x04 || op == 0x0C || op == 0x14 || op == 0x1C ||
               op == 0x24 || op == 0x2C || op == 0x34 || op == 0x3C ||
               op == 0x6A || op == 0xA8 || op == 0xCD ||
               (op >= 0xB0 && op <= 0xB7) || (op >= 0xE4 && op <= 0xE7)) {
        i += 1;
    } else if (op == 0x05 || op == 0x0D || op == 0x15 || op == 0x1D ||
               op == 0x25 || op == 0x2D || op == 0x35 || op == 0x3D ||
               op == 0x68 || op == 0xA9) {
        i += has_66 ? 2 : 4;
    } else if (op >= 0xB8 && op <= 0xBF) {
        i += rex_w ? 8 : (has_66 ? 2 : 4);
    } else if (op == 0xC8) {
        i += 3;
    } else if ((op <= 0x3B && (op & 7) <= 3) || op == 0x63 ||
               (op >= 0x84 && op <= 0x8B) || op == 0x8D || op == 0x8F ||
               (op >= 0xD0 && op <= 0xD3) || op == 0xFE || op == 0xFF) {
        if (!parse_modrm(reg)) return {};
    } else if (op == 0x6B || op == 0x80 || op == 0x82 || op == 0x83 ||
               op == 0xC0 || op == 0xC1 || op == 0xC6) {
        if (!parse_modrm(reg)) return {};
        i += 1;
    } else if (op == 0x69 || op == 0x81 || op == 0xC7) {
        if (!parse_modrm(reg)) return {};
        i += has_66 ? 2 : 4;
    } else if (op == 0xF6) {
        if (!parse_modrm(reg)) return {};
        if (reg == 0 || reg == 1) i += 1;
    } else if (op == 0xF7) {
        if (!parse_modrm(reg)) return {};
        if (reg == 0 || reg == 1) i += has_66 ? 2 : 4;
    } else {
        return {};
    }

    if (i > max_len || i > 15) return {};
    info.len = static_cast<uint8_t>(i);
    return info;
}

// Build a trampoline into `tramp` (at runtime address `tramp_addr`) copying >= `min_bytes`
// from `src` (at runtime address `src_addr`) and ending with an absolute jump back.
// Returns number of source bytes copied, or 0 on failure.
inline size_t build_trampoline(const uint8_t *src, uintptr_t src_addr,
                               uint8_t *tramp, uintptr_t tramp_addr,
                               size_t min_bytes, size_t max_tramp) {
    size_t copied = 0;
    while (copied < min_bytes) {
        InsnInfo insn = decode_x64_insn(src + copied, 32 - copied);
        if (insn.len == 0 || insn.unsafe || copied + insn.len + 14 > max_tramp) return 0;
        std::memcpy(tramp + copied, src + copied, insn.len);
        int8_t disp_off = insn.rip_disp_off >= 0 ? insn.rip_disp_off : insn.rel32_off;
        if (disp_off >= 0) {
            int32_t old_disp = 0;
            std::memcpy(&old_disp, src + copied + disp_off, 4);
            int64_t orig_target = static_cast<int64_t>(src_addr + copied + insn.len) + old_disp;
            int64_t new_disp = orig_target - static_cast<int64_t>(tramp_addr + copied + insn.len);
            if (new_disp < INT32_MIN || new_disp > INT32_MAX) return 0;
            int32_t d = static_cast<int32_t>(new_disp);
            std::memcpy(tramp + copied + disp_off, &d, 4);
        }
        copied += insn.len;
    }
    // ff 25 00 00 00 00 <64-bit return address>
    uint8_t *tail = tramp + copied;
    tail[0] = 0xFF;
    tail[1] = 0x25;
    std::memset(tail + 2, 0, 4);
    uint64_t ret_addr = static_cast<uint64_t>(src_addr + copied);
    std::memcpy(tail + 6, &ret_addr, 8);
    return copied;
}

#ifdef _WIN32
inline uint8_t *alloc_nearby_page(uintptr_t target) {
    const uintptr_t gran = 0x10000;
    const uintptr_t max_dist = 0x70000000;
    const uintptr_t low = target > max_dist ? (target - max_dist) & ~(gran - 1) : gran;
    const uintptr_t high = target + max_dist;

    auto try_range = [&](uintptr_t start, uintptr_t end) -> uint8_t * {
        for (uintptr_t addr = start; addr < end;) {
            MEMORY_BASIC_INFORMATION mbi{};
            if (!VirtualQuery(reinterpret_cast<void *>(addr), &mbi, sizeof(mbi))) break;
            if (mbi.State == MEM_FREE) {
                uintptr_t aligned = (reinterpret_cast<uintptr_t>(mbi.BaseAddress) + gran - 1) & ~(gran - 1);
                uintptr_t region_end = reinterpret_cast<uintptr_t>(mbi.BaseAddress) + mbi.RegionSize;
                if (aligned + 4096 <= region_end && aligned >= low && aligned < high) {
                    void *mem = VirtualAlloc(reinterpret_cast<void *>(aligned), 4096,
                                             MEM_COMMIT | MEM_RESERVE, PAGE_EXECUTE_READWRITE);
                    if (mem) return static_cast<uint8_t *>(mem);
                }
            }
            uintptr_t next = reinterpret_cast<uintptr_t>(mbi.BaseAddress) + mbi.RegionSize;
            if (next <= addr) break;
            addr = next;
        }
        return nullptr;
    };

    if (uint8_t *mem = try_range((target & ~(gran - 1)) + gran, high)) return mem;
    return try_range(low, target & ~(gran - 1));
}

template <typename Fn>
inline bool install(void *target_ptr, Fn detour, Fn *out_trampoline) {
    if (!target_ptr || !detour || !out_trampoline) return false;
    auto *target = static_cast<uint8_t *>(target_ptr);
    uintptr_t target_addr = reinterpret_cast<uintptr_t>(target);

    uint8_t *page = alloc_nearby_page(target_addr);
    if (!page) return false;

    // Layout inside page:
    //   [0..13]  relay: ff 25 00 00 00 00 <detour>
    //   [16..63] trampoline: relocated prologue + ff 25 00 00 00 00 <target + copied>
    page[0] = 0xFF;
    page[1] = 0x25;
    std::memset(page + 2, 0, 4);
    uint64_t detour_addr = reinterpret_cast<uint64_t>(reinterpret_cast<void *>(detour));
    std::memcpy(page + 6, &detour_addr, 8);

    uint8_t *tramp = page + 16;
    size_t copied = build_trampoline(target, target_addr, tramp, reinterpret_cast<uintptr_t>(tramp), 5, 48);
    if (copied < 5) {
        VirtualFree(page, 0, MEM_RELEASE);
        return false;
    }

    int64_t rel = reinterpret_cast<int64_t>(page) - static_cast<int64_t>(target_addr + 5);
    if (rel < INT32_MIN || rel > INT32_MAX) {
        VirtualFree(page, 0, MEM_RELEASE);
        return false;
    }

    DWORD old_prot = 0;
    if (!VirtualProtect(target, copied, PAGE_EXECUTE_READWRITE, &old_prot)) {
        VirtualFree(page, 0, MEM_RELEASE);
        return false;
    }
    // Other threads can enter the detour as soon as the jump is written.
    FlushInstructionCache(GetCurrentProcess(), page, 64);
    *out_trampoline = reinterpret_cast<Fn>(reinterpret_cast<void *>(tramp));
    std::atomic_thread_fence(std::memory_order_seq_cst);
    target[0] = 0xE9;
    int32_t rel32 = static_cast<int32_t>(rel);
    std::memcpy(target + 1, &rel32, 4);
    for (size_t i = 5; i < copied; i++) target[i] = 0x90;
    DWORD dummy = 0;
    VirtualProtect(target, copied, old_prot, &dummy);
    FlushInstructionCache(GetCurrentProcess(), target, copied);
    return true;
}
#endif

}  // namespace cam_hook
