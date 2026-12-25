#pragma once

#include <windows.h>
#include <d3d9.h>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <vector>

extern "C" {
#include <x264.h>
#include <libswscale/swscale.h>
}

namespace play_video {
    struct Frame {
        std::vector<uint8_t> bytes;
        uint64_t pts = 0;
        bool idr = false;
    };

    // What the game asked for, after spice2x applied -iidxreccqp. Every encoder has to follow it.
    struct Settings {
        unsigned qp_p = 30, qp_i = 27, gop = 0;
        unsigned profile = 100; // profile_idc
    };

    // Reads back D3D9 ARGB surfaces.
    class SurfaceReader {
        IDirect3DSurface9 *staging = nullptr;
        IDirect3DQuery9 *copied = nullptr;
        bool tracked = false;

    public:
        SurfaceReader() = default;
        SurfaceReader(const SurfaceReader &) = delete;
        SurfaceReader &operator=(const SurfaceReader &) = delete;

        ~SurfaceReader() {
            if (copied) {
                copied->Release();
            }
            if (staging) {
                staging->Release();
            }
        }

        // Snapshot the source before the game reuses it. DXVK queues the transfer here
        // and waits for it only when the staging surface is locked. Track it to use wait().
        bool capture(IDirect3DDevice9 *device, IDirect3DSurface9 *source, unsigned width, unsigned height,
                bool track = false) {
            tracked = false;
            D3DSURFACE_DESC d {};
            if (!device || !source || FAILED(source->GetDesc(&d)) || d.Width != width || d.Height != height ||
                    (d.Format != D3DFMT_A8R8G8B8 && d.Format != D3DFMT_X8R8G8B8)) {
                return false;
            }
            if (!staging && FAILED(device->CreateOffscreenPlainSurface(
                    width, height, d.Format, D3DPOOL_SYSTEMMEM, &staging, nullptr))) {
                return false;
            }
            if (FAILED(device->GetRenderTargetData(source, staging))) {
                return false;
            }
            tracked = track && (copied || SUCCEEDED(device->CreateQuery(D3DQUERYTYPE_EVENT, &copied))) &&
                      SUCCEEDED(copied->Issue(D3DISSUE_END));
            return true;
        }

        // Call this before consume() on another thread. LockRect also waits for the transfer, but DXVK
        // holds the device lock meanwhile, which stops the game at its next Direct3D call.
        void wait() {
            // Give up after a second or two, and let LockRect report what's wrong.
            for (int i = 0; tracked && i < 1000 && copied->GetData(nullptr, 0, D3DGETDATA_FLUSH) == S_FALSE; ++i) {
                Sleep(1);
            }
            tracked = false;
        }

        template<typename Use>
        bool consume(Use use) {
            D3DLOCKED_RECT map {};
            if (!staging || FAILED(staging->LockRect(&map, nullptr, D3DLOCK_READONLY))) {
                return false;
            }
            const bool ok = use(static_cast<const uint8_t *>(map.pBits), static_cast<int>(map.Pitch));
            staging->UnlockRect();
            return ok;
        }
    };

    // Zero-latency x264 encoder.
    class Video {
        x264_t *codec = nullptr;
        x264_picture_t picture {};
        SwsContext *scale = nullptr;
        SurfaceReader reader;
        unsigned width = 0, height = 0;
        int64_t frame = 0;
        std::vector<uint8_t> headers;

    public:
        Video() = default;
        Video(const Video &) = delete;
        Video &operator=(const Video &) = delete;

        ~Video() {
            if (codec) {
                x264_encoder_close(codec);
            }
            if (picture.img.plane[0]) {
                x264_picture_clean(&picture);
            }
            sws_freeContext(scale);
        }

        bool init(unsigned w, unsigned h, unsigned num, unsigned den, const Settings &settings) {
            if (codec || picture.img.plane[0] || !w || !h || ((w | h) & 1) ||
                    w > 4096 || h > 4096 || !num || !den || num / den > 240) {
                return false;
            }
            x264_param_t p {};
            if (x264_param_default_preset(&p, "ultrafast", "zerolatency") < 0) {
                return false;
            }
            p.i_width = static_cast<int>(width = w);
            p.i_height = static_cast<int>(height = h);
            p.i_csp = X264_CSP_I420;
            p.i_fps_num = p.i_timebase_den = num;
            p.i_fps_den = p.i_timebase_num = den;
            p.b_vfr_input = 0;
            p.i_threads = 4;
            p.b_sliced_threads = 1;
            p.analyse.b_transform_8x8 = 1;
            p.b_repeat_headers = 1;
            p.b_annexb = 1;
            p.i_keyint_max = static_cast<int>(settings.gop);
            p.rc.i_rc_method = X264_RC_CQP;
            p.rc.i_qp_constant = static_cast<int>(settings.qp_p);
            // x264 takes the I frame level as a ratio.
            p.rc.f_ip_factor = std::exp2((static_cast<float>(settings.qp_p) - static_cast<float>(settings.qp_i)) / 6);
            p.i_log_level = X264_LOG_ERROR;
            if (x264_param_apply_profile(&p,
                    settings.profile == 66 ? "baseline" : settings.profile == 77 ? "main" : "high") < 0 ||
                    x264_picture_alloc(&picture, X264_CSP_I420, static_cast<int>(w), static_cast<int>(h)) < 0) {
                return false;
            }
            scale = sws_getContext(static_cast<int>(w), static_cast<int>(h), AV_PIX_FMT_BGRA,
                    static_cast<int>(w), static_cast<int>(h), AV_PIX_FMT_YUV420P,
                    SWS_FAST_BILINEAR, nullptr, nullptr, nullptr);
            codec = x264_encoder_open(&p);
            if (!codec || !scale) {
                return false;
            }
            x264_nal_t *nal = nullptr;
            int n = 0;
            if (x264_encoder_headers(codec, &nal, &n) <= 0) {
                return false;
            }
            for (int i = 0; i < n; ++i) {
                if (nal[i].i_type == NAL_SPS || nal[i].i_type == NAL_PPS) {
                    headers.insert(headers.end(), nal[i].p_payload, nal[i].p_payload + nal[i].i_payload);
                }
            }
            return !headers.empty();
        }

        const std::vector<uint8_t> &sequence() const { return headers; }

        bool convert(const uint8_t *bgra, int stride) {
            if (!scale || !bgra || stride < static_cast<int>(width * 4)) {
                return false;
            }
            const uint8_t *pixels[] = { bgra, nullptr, nullptr, nullptr };
            int strides[] = { stride, 0, 0, 0 };
            return sws_scale(scale, pixels, strides, 0, static_cast<int>(height),
                    picture.img.plane, picture.img.i_stride) == static_cast<int>(height);
        }

        bool read(IDirect3DDevice9 *device, IDirect3DSurface9 *source) {
            return reader.capture(device, source, width, height) && reader.consume(
                    [this](const uint8_t *bgra, int stride) { return convert(bgra, stride); });
        }

        bool encode(Frame &out, uint64_t pts, bool force) {
            if (!codec) {
                return false;
            }
            picture.i_pts = frame++;
            picture.i_type = force ? X264_TYPE_IDR : X264_TYPE_AUTO;
            x264_picture_t result {};
            x264_nal_t *nal = nullptr;
            int count = 0;
            const int bytes = x264_encoder_encode(codec, &nal, &count, &picture, &result);
            if (bytes <= 0 || !count) {
                return false;
            }
            out.bytes.assign(nal[0].p_payload, nal[0].p_payload + bytes);
            out.pts = pts;
            out.idr = result.b_keyframe != 0;
            return true;
        }
    };
}
