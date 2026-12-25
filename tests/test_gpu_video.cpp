// Runs GpuVideo against a pretend device and a pretend spice2tux-encoder. See `make test-gpu-video`.
#include <winsock2.h>
#include <ws2tcpip.h>
#include "../encoder/protocol.h"
#include "../plugins/play_video/gpu_video.h"
#include "fake_d3d9.h"

#include <cstdio>
#include <cstdlib>
#include <thread>

using namespace play_video;

#define CHECK(condition) do { if (!(condition)) { \
    std::fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #condition); std::exit(1); } } while (0)

namespace {
    constexpr unsigned frames = 12;

    bool read_all(SOCKET link, void *data, int size) {
        for (auto *p = static_cast<char *>(data); size > 0;) {
            const int n = recv(link, p, size, 0);
            if (n <= 0) {
                return false;
            }
            p += n;
            size -= n;
        }
        return true;
    }

    // Replies with the first pixel of every frame. Hangs up instead of answering frame `quit`.
    void encoder(SOCKET listener, const uint8_t *shared, unsigned quit) {
        const SOCKET link = accept(listener, nullptr, nullptr);
        enc_open want {};
        CHECK(read_all(link, &want, sizeof(want)) && want.width == FAKE_WIDTH && want.height == FAKE_HEIGHT);
        enc_opened opened {};
        opened.ok = opened.headers = 1;
        std::snprintf(opened.name, sizeof(opened.name), "fake");
        send(link, reinterpret_cast<const char *>(&opened), sizeof(opened), 0);
        send(link, "h", 1, 0);
        enc_frame request {};
        for (unsigned n = 0; n != quit && read_all(link, &request, sizeof(request)); ++n) {
            CHECK(request.slot < ENC_SLOTS);
            const uint8_t *frame = shared + ENC_HEADER_BYTES + request.slot * FAKE_WIDTH * FAKE_HEIGHT * 4;
            const enc_packet packet { 1, 0 };
            send(link, reinterpret_cast<const char *>(&packet), sizeof(packet), 0);
            send(link, reinterpret_cast<const char *>(frame), 1, 0);
        }
        closesocket(link);
    }

    struct Result {
        unsigned good = 0, rejected = 0, failed = 0;
        uint8_t shown[frames] {}; // Frame i is drawn as i + 1. Zero: empty.
    };

    Result record(const wchar_t *path, bool multithreaded, unsigned fail_lock, unsigned quit) {
        fake_multithreaded = multithreaded;
        fake_fail_lock = static_cast<LONG>(fail_lock);
        fake_locks = 0;
        fake_early_locks = 0;
        fake_other_thread = 0;

        const HANDLE file = CreateFileW(path, GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr, CREATE_ALWAYS, 0, nullptr);
        const DWORD bytes = ENC_HEADER_BYTES + FAKE_WIDTH * FAKE_HEIGHT * 4 * ENC_SLOTS;
        const HANDLE mapping = CreateFileMappingW(file, nullptr, PAGE_READWRITE, 0, bytes, nullptr);
        auto *shared = static_cast<uint8_t *>(MapViewOfFile(mapping, FILE_MAP_ALL_ACCESS, 0, 0, 0));
        CHECK(shared);

        const SOCKET listener = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        sockaddr_in address {};
        address.sin_family = AF_INET;
        address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        int size = sizeof(address);
        CHECK(!bind(listener, reinterpret_cast<sockaddr *>(&address), size) && !listen(listener, 1) &&
              !getsockname(listener, reinterpret_cast<sockaddr *>(&address), &size));
        auto *header = reinterpret_cast<enc_file_header *>(shared);
        header->magic = ENC_MAGIC;
        header->version = ENC_VERSION;
        header->port = ntohs(address.sin_port);
        std::thread helper(encoder, listener, shared, quit);

        Result result;
        IDirect3DSurface9 *target = fake_target();
        {
            GpuVideo video;
            CHECK(video.init(fake_device(), FAKE_WIDTH, FAKE_HEIGHT, 60, 1, {}));
            Frame out[frames];
            HANDLE done[frames];
            bool queued[frames] {};
            for (unsigned i = 0; i < frames; ++i) {
                done[i] = CreateEventW(nullptr, FALSE, FALSE, nullptr);
                fake_paint(target, static_cast<BYTE>(i + 1));
                queued[i] = video.submit(fake_device(), target, out[i], i, false, done[i]);
                result.rejected += !queued[i];
            }
            for (unsigned i = 0; i < frames; ++i) {
                if (queued[i]) {
                    CHECK(WaitForSingleObject(done[i], 15000) == WAIT_OBJECT_0);
                    CHECK(out[i].pts == i);
                    result.shown[i] = out[i].bytes.empty() ? 0 : out[i].bytes[0];
                    result.good += result.shown[i] == i + 1;
                }
                CloseHandle(done[i]);
            }
            result.failed = video.drain();
        }
        target->Release();
        helper.join();
        closesocket(listener);
        UnmapViewOfFile(shared);
        CloseHandle(mapping);
        CloseHandle(file);
        CHECK(fake_objects == 0);
        return result;
    }
}

int main() {
    WSADATA data;
    CHECK(!WSAStartup(MAKEWORD(2, 2), &data));
    wchar_t folder[MAX_PATH], path[MAX_PATH];
    CHECK(GetTempPathW(MAX_PATH, folder) && GetTempFileNameW(folder, L"gpu", 0, path));
    SetEnvironmentVariableW(L"SPICE_RECORD_FRAMES", path);

    // Everything arrives, and the worker never locks a surface that's still being copied.
    Result r = record(path, true, 0, ~0u);
    CHECK(r.good == frames && !r.failed && !r.rejected && !fake_early_locks);
    CHECK(fake_other_thread == static_cast<LONG>(frames));

    // One bad readback repeats the frame before it, so the recording has no gap.
    r = record(path, true, 3, ~0u);
    CHECK(r.good == frames - 1 && r.failed == 1 && !r.rejected && r.shown[2] == 2);

    // The last one, with nothing after it to push it through.
    r = record(path, true, frames, ~0u);
    CHECK(r.good == frames - 1 && r.failed == 1 && !r.rejected && r.shown[frames - 1] == frames - 1);

    // Once the helper is gone, every frame is counted and none hangs.
    r = record(path, true, 0, 5);
    CHECK(r.good == 5 && r.failed + r.rejected == frames - 5);

    // Other threads can't use a device that isn't multithreaded, so submit reads the frame itself.
    r = record(path, false, 0, ~0u);
    CHECK(r.good == frames && !r.failed && !r.rejected && !fake_other_thread);
    r = record(path, false, 3, ~0u);
    CHECK(r.good == frames - 1 && !r.failed && r.rejected == 1);

    DeleteFileW(path);
    std::puts("test_gpu_video passed");
}
