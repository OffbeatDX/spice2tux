#include <winsock2.h>
#include <ws2tcpip.h>
#include "gpu_video.h"
#include "../../encoder/protocol.h"

#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <deque>
#include <mutex>
#include <thread>

namespace play_video {
    // DXVK's interface for Vulkan handles. Direct3D can report another GPU than the real one.
    // In an anonymous namespace, GCC sees that nothing implements this and breaks the call.
    struct DxvkDevice : IUnknown {
        virtual void STDMETHODCALLTYPE GetVulkanHandles(void **instance, void **physical, void **device) = 0;
    };

    namespace {
        constexpr GUID dxvk_device_iid {
            0x2eaa4b89, 0x0107, 0x4bdb, { 0x87, 0xf7, 0x0f, 0x54, 0x1c, 0x49, 0x3c, 0xe0 } };

        struct VulkanPciInfo {
            uint32_t type = 1000212000; // VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PCI_BUS_INFO_PROPERTIES_EXT
            void *next = nullptr;
            uint32_t domain = ~0u, bus = 0, slot = 0, function = 0;
        };
        struct VulkanProperties {
            uint32_t type = 1000059001; // VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2
            void *next = nullptr;
            uint32_t api = 0, driver = 0, vendor = 0, device = 0;
            alignas(8) uint8_t rest[2048] {}; // More than VkPhysicalDeviceProperties needs.
        };

        enc_gpu find_gpu(IDirect3DDevice9 *device) {
            enc_gpu gpu {};
            DxvkDevice *dxvk = nullptr;
            if (SUCCEEDED(device->QueryInterface(dxvk_device_iid, reinterpret_cast<void **>(&dxvk))) && dxvk) {
                void *instance = nullptr, *physical = nullptr, *logical = nullptr;
                dxvk->GetVulkanHandles(&instance, &physical, &logical);
                dxvk->Release();
                const HMODULE vulkan = GetModuleHandleW(L"vulkan-1.dll");
                const HMODULE wine_vulkan = vulkan ? vulkan : GetModuleHandleW(L"winevulkan.dll");
                using Query = void (WINAPI *)(void *, VulkanProperties *);
                const auto query = wine_vulkan ? reinterpret_cast<Query>(reinterpret_cast<void *>(
                    GetProcAddress(wine_vulkan, "vkGetPhysicalDeviceProperties2"))) : nullptr;
                if (query && physical) {
                    VulkanPciInfo pci;
                    VulkanProperties properties;
                    properties.next = &pci;
                    query(physical, &properties);
                    gpu.vendor = properties.vendor;
                    gpu.device = properties.device;
                    if (pci.domain != ~0u) {
                        gpu.has_pci = 1;
                        gpu.domain = pci.domain;
                        gpu.bus = pci.bus;
                        gpu.slot = pci.slot;
                        gpu.function = pci.function;
                    }
                    return gpu;
                }
            }
            D3DDEVICE_CREATION_PARAMETERS created {};
            D3DADAPTER_IDENTIFIER9 id {};
            IDirect3D9 *d3d = nullptr;
            if (SUCCEEDED(device->GetCreationParameters(&created)) && SUCCEEDED(device->GetDirect3D(&d3d))) {
                if (SUCCEEDED(d3d->GetAdapterIdentifier(created.AdapterOrdinal, 0, &id))) {
                    gpu.vendor = id.VendorId;
                    gpu.device = id.DeviceId;
                }
                d3d->Release();
            }
            return gpu;
        }

        // The game's frame data, mapped by both sides.
        struct SharedFile {
            HANDLE mapping = nullptr;
            void *view = nullptr;

            ~SharedFile() {
                if (view) {
                    UnmapViewOfFile(view);
                }
                if (mapping) {
                    CloseHandle(mapping);
                }
            }

            bool open() {
                wchar_t path[1024] {};
                const DWORD length = GetEnvironmentVariableW(L"SPICE_RECORD_FRAMES", path, ARRAYSIZE(path));
                if (!length || length >= ARRAYSIZE(path)) {
                    return false;
                }
                const HANDLE file = CreateFileW(path, GENERIC_READ | GENERIC_WRITE,
                    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING, 0, nullptr);
                if (file == INVALID_HANDLE_VALUE) {
                    return false;
                }
                mapping = CreateFileMappingW(file, nullptr, PAGE_READWRITE, 0, 0, nullptr);
                CloseHandle(file);
                return mapping != nullptr;
            }

            bool map(uint64_t offset, size_t size) {
                if (view) {
                    UnmapViewOfFile(view);
                }
                view = MapViewOfFile(mapping, FILE_MAP_READ | FILE_MAP_WRITE,
                    static_cast<DWORD>(offset >> 32), static_cast<DWORD>(offset), size);
                return view != nullptr;
            }
        };
    }

    struct GpuVideo::State {
        struct Pending {
            Frame *frame;
            uint64_t pts;
            HANDLE event;
            enc_frame request;
            bool repeated = false; // Readback failed, so this shows the previous picture.
        };

        SharedFile file;
        SOCKET link = INVALID_SOCKET;
        bool winsock = false;
        SurfaceReader readers[ENC_SLOTS];
        bool multithreaded = false;
        unsigned width = 0, height = 0, next_slot = 0;
        std::vector<uint8_t> headers;
        char name[80] {};
        std::mutex lock;
        std::condition_variable changed;
        std::deque<Pending> pending;
        bool stopping = false, failed = false;
        // The first sent entries are awaiting replies. The rest await readback.
        size_t sent = 0;
        unsigned full_queue_waits = 0, failed_frames = 0;
        std::thread sender, worker;

        ~State() {
            {
                std::unique_lock guard(lock);
                changed.wait(guard, [this] { return pending.empty(); });
                stopping = true;
            }
            changed.notify_all();
            if (sender.joinable()) {
                sender.join();
            }
            if (worker.joinable()) {
                worker.join();
            }
            if (full_queue_waits) {
                std::fprintf(stderr, "Play Video: waited for a free frame slot %u times\n", full_queue_waits);
            }
            if (link != INVALID_SOCKET) {
                closesocket(link);
            }
            if (winsock) {
                WSACleanup();
            }
        }

        bool send_all(const void *data, int size) {
            for (auto *p = static_cast<const char *>(data); size > 0;) {
                const int n = send(link, p, size, 0);
                if (n <= 0) {
                    return false;
                }
                p += n;
                size -= n;
            }
            return true;
        }

        bool receive_all(void *data, size_t size) {
            for (auto *p = static_cast<char *>(data); size;) {
                const int n = recv(link, p, static_cast<int>(size), 0);
                if (n <= 0) {
                    return false;
                }
                p += n;
                size -= static_cast<size_t>(n);
            }
            return true;
        }

        bool connect_helper(uint16_t port) {
            WSADATA data;
            winsock = WSAStartup(MAKEWORD(2, 2), &data) == 0;
            if (!winsock || (link = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP)) == INVALID_SOCKET) {
                return false;
            }
            const DWORD timeout = 10000;
            const BOOL yes = TRUE;
            setsockopt(link, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char *>(&timeout), sizeof(timeout));
            setsockopt(link, SOL_SOCKET, SO_SNDTIMEO, reinterpret_cast<const char *>(&timeout), sizeof(timeout));
            setsockopt(link, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char *>(&yes), sizeof(yes));
            sockaddr_in address {};
            address.sin_family = AF_INET;
            address.sin_port = htons(port);
            address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
            return connect(link, reinterpret_cast<sockaddr *>(&address), sizeof(address)) == 0;
        }

        bool copy_pixels(unsigned slot) {
            const size_t row = static_cast<size_t>(width) * 4;
            auto *pixels = static_cast<uint8_t *>(file.view) + slot * (row * height);
            readers[slot].wait();
            return readers[slot].consume([&](const uint8_t *bgra, int stride) {
                if (!bgra || stride < static_cast<int>(row)) {
                    return false;
                }
                if (static_cast<size_t>(stride) == row) {
                    std::memcpy(pixels, bgra, row * height);
                } else {
                    for (unsigned y = 0; y < height; ++y) {
                        std::memcpy(pixels + y * row, bgra + static_cast<size_t>(y) * stride, row);
                    }
                }
                return true;
            });
        }

        // An empty frame makes the MP4 writer give up on the whole recording. Show the last picture again.
        void repeat_previous(unsigned slot) {
            const size_t bytes = static_cast<size_t>(width) * 4 * height;
            auto *pixels = static_cast<uint8_t *>(file.view);
            std::memcpy(pixels + slot * bytes, pixels + (slot + ENC_SLOTS - 1) % ENC_SLOTS * bytes, bytes);
        }

        // Keep readback in flight while the helper encodes earlier frames. Never
        // hold the queue lock across D3D calls, socket I/O or the full-frame copy.
        void send_frames() {
            std::unique_lock guard(lock);
            bool send_failed = false, read_failed = false;
            for (;;) {
                changed.wait(guard, [this] { return stopping || sent < pending.size(); });
                if (stopping) {
                    return;
                }
                const enc_frame request = pending[sent].request;
                if (!failed && !send_failed) {
                    guard.unlock();
                    const bool repeated = multithreaded && !copy_pixels(request.slot);
                    if (repeated) {
                        repeat_previous(request.slot);
                        if (!read_failed) {
                            read_failed = true;
                            std::fprintf(stderr, "Play Video: couldn't read a frame back, so the last one is repeated\n");
                        }
                    }
                    if (!send_all(&request, sizeof(request))) {
                        send_failed = true;
                        // Wake the receiver so it completes all outstanding events.
                        shutdown(link, SD_BOTH);
                    }
                    guard.lock();
                    pending[sent].repeated = repeated;
                }
                ++sent;
                changed.notify_all();
            }
        }

        // Replies come back in the order the frames were sent.
        void run() {
            std::unique_lock guard(lock);
            for (;;) {
                changed.wait(guard, [this] { return stopping || sent != 0; });
                if (sent == 0) {
                    return;
                }
                const Pending item = pending.front();
                bool ok = !failed;
                guard.unlock();
                enc_packet packet {};
                if (ok) {
                    ok = receive_all(&packet, sizeof(packet)) && packet.bytes && packet.bytes <= ENC_MAX_PACKET;
                    try {
                        item.frame->bytes.resize(ok ? packet.bytes : 0);
                    } catch (const std::bad_alloc &) {
                        ok = false;
                    }
                    ok = ok && receive_all(item.frame->bytes.data(), packet.bytes);
                }
                if (!ok) {
                    item.frame->bytes.clear();
                }
                item.frame->pts = item.pts;
                item.frame->idr = packet.idr != 0;
                guard.lock();
                if (!ok || item.repeated) {
                    ++failed_frames;
                }
                if (!ok && !failed) {
                    failed = true;
                    std::fprintf(stderr, "Play Video: the GPU encoder stopped, so this recording is incomplete\n");
                }
                pending.pop_front();
                --sent;
                changed.notify_all();
                if (item.event) {
                    SetEvent(item.event);
                }
            }
        }
    };

    GpuVideo::GpuVideo() = default;
    GpuVideo::~GpuVideo() = default;

    bool GpuVideo::init(IDirect3DDevice9 *device, unsigned w, unsigned h, unsigned num, unsigned den,
            const Settings &settings) {
        auto s = std::make_unique<State>();
        if (state || !device || !s->file.open() || !s->file.map(0, sizeof(enc_file_header))) {
            return false;
        }
        const auto shared = *static_cast<const enc_file_header *>(s->file.view);
        if (shared.magic != ENC_MAGIC || shared.version != ENC_VERSION) {
            return false;
        }
        enc_open want {};
        want.magic = ENC_MAGIC;
        want.version = ENC_VERSION;
        std::memcpy(want.token, shared.token, sizeof(want.token));
        want.width = s->width = w;
        want.height = s->height = h;
        want.fps_num = num;
        want.fps_den = den;
        want.qp_p = settings.qp_p;
        want.qp_i = settings.qp_i;
        want.gop = settings.gop;
        want.profile = settings.profile;
        want.gpu = find_gpu(device);
        enc_opened opened {};
        if (!s->connect_helper(static_cast<uint16_t>(shared.port)) || !s->send_all(&want, sizeof(want)) ||
                !s->receive_all(&opened, sizeof(opened)) || !opened.ok || opened.session >= ENC_SESSIONS ||
                !opened.headers || opened.headers > 65536) {
            return false;
        }
        s->headers.resize(opened.headers);
        opened.name[sizeof(opened.name) - 1] = 0;
        std::snprintf(s->name, sizeof(s->name), "%s", opened.name);
        const size_t frame_bytes = static_cast<size_t>(w) * h * 4;
        if (!s->receive_all(s->headers.data(), s->headers.size()) ||
                !s->file.map(ENC_HEADER_BYTES + static_cast<uint64_t>(opened.session) * ENC_REGION_BYTES,
                    frame_bytes * ENC_SLOTS)) {
            return false;
        }
        D3DDEVICE_CREATION_PARAMETERS created {};
        s->multithreaded = SUCCEEDED(device->GetCreationParameters(&created)) &&
                           (created.BehaviorFlags & D3DCREATE_MULTITHREADED);
        try {
            s->worker = std::thread(&State::run, s.get());
            s->sender = std::thread(&State::send_frames, s.get());
        } catch (const std::system_error &) {
            return false;
        }
        state = std::move(s);
        return true;
    }

    const char *GpuVideo::name() const { return state->name; }
    const std::vector<uint8_t> &GpuVideo::sequence() const { return state->headers; }

    bool GpuVideo::submit(IDirect3DDevice9 *device, IDirect3DSurface9 *source, Frame &out,
            uint64_t pts, bool force, HANDLE event) {
        auto &s = *state;
        {
            std::unique_lock guard(s.lock);
            if (s.pending.size() == ENC_SLOTS) {
                ++s.full_queue_waits;
                s.changed.wait(guard, [&s] { return s.failed || s.pending.size() < ENC_SLOTS; });
            }
            if (s.failed) {
                return false;
            }
        }
        const unsigned slot = s.next_slot;
        if (!s.readers[slot].capture(device, source, s.width, s.height, s.multithreaded) ||
                (!s.multithreaded && !s.copy_pixels(slot))) {
            return false;
        }
        {
            std::lock_guard guard(s.lock);
            s.pending.push_back({ &out, pts, event, { slot, force } });
            s.next_slot = (slot + 1) % ENC_SLOTS;
        }
        s.changed.notify_all();
        return true;
    }

    void GpuVideo::wait(const Frame &frame) {
        auto &s = *state;
        std::unique_lock guard(s.lock);
        s.changed.wait(guard, [&] {
            return std::none_of(s.pending.begin(), s.pending.end(),
                [&](const auto &item) { return item.frame == &frame; });
        });
    }

    unsigned GpuVideo::drain() {
        std::unique_lock guard(state->lock);
        state->changed.wait(guard, [this] { return state->pending.empty(); });
        return state->failed_frames;
    }
}
