#pragma once

#include "video.h"
#include <memory>

namespace play_video {
    // Sends frames to spice2tux-encoder, which runs outside Wine and encodes on the graphics card.
    class GpuVideo {
        struct State;
        std::unique_ptr<State> state;

    public:
        GpuVideo();
        ~GpuVideo();

        // False if the helper isn't running or no GPU can encode. Use x264 then.
        bool init(IDirect3DDevice9 *device, unsigned w, unsigned h, unsigned num, unsigned den,
                const Settings &settings);
        const char *name() const;
        const std::vector<uint8_t> &sequence() const;
        // Queues a snapshot before the game can reuse the surface. The event is set when the frame is encoded.
        bool submit(IDirect3DDevice9 *device, IDirect3DSurface9 *source, Frame &out,
                uint64_t pts, bool force, HANDLE event);
        // Wait for one frame, or for all of them.
        void wait(const Frame &frame);
        unsigned drain();
    };
}
