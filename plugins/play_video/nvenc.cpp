// Standalone NVENC shim for IIDX Play Video under Wine.
// Adapted from Offbeat's nvencoder-amf shim (MIT).
// Encodes D3D9 ARGB surfaces on the graphics card through spice2tux-encoder, or
// with x264 if that isn't possible. Also installs generic Media Foundation
// IAT hooks (AAC-LC MFT + MP4 sink) without requiring a forked spice64.exe or
// hardcoded per-build game offsets.
#include "gpu_video.h"
#include "video.h"
#include "external/nvenc/nvEncodeAPI.h"

#include <atomic>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <new>

namespace play_video {
    bool install_mf_hooks(HMODULE target, bool register_now, bool audio_only = false);
}

namespace {
    using namespace play_video;
    std::atomic<bool> enabled { false };

    bool env_enabled() {
        wchar_t val[4] {};
        return GetEnvironmentVariableW(L"SPICE_IIDX_RECORD", val, 4) == 1 && val[0] == L'1';
    }

    bool recorder_enabled() {
        if (enabled.load(std::memory_order_relaxed)) {
            return true;
        }
        if (env_enabled() && play_video::install_mf_hooks(nullptr, true)) {
            enabled.store(true, std::memory_order_release);
            return true;
        }
        return false;
    }

    struct Session {
        IDirect3DDevice9 *device = nullptr;
        Video video;
        GpuVideo gpu_video;
        bool gpu = false;
        std::mutex lock;
        unsigned submitted = 0;
        unsigned failed = 0;

        ~Session() {
            if (device) {
                device->Release();
            }
        }
    };

    NVENCSTATUS NVENCAPI open_session(NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS *p, void **out) {
        if (!p || !out || !p->device || p->deviceType != NV_ENC_DEVICE_TYPE_DIRECTX) {
            return NV_ENC_ERR_INVALID_PARAM;
        }
        auto *s = new (std::nothrow) Session;
        if (!s) {
            return NV_ENC_ERR_OUT_OF_MEMORY;
        }
        s->device = static_cast<IDirect3DDevice9 *>(p->device);
        s->device->AddRef();
        *out = s;
        return NV_ENC_SUCCESS;
    }

    NVENCSTATUS NVENCAPI legacy(void *, uint32_t, void **) { return NV_ENC_ERR_UNSUPPORTED_PARAM; }

    NVENCSTATUS NVENCAPI destroy(void *s) {
        auto *session = static_cast<Session *>(s);
        if (session) {
            if (session->gpu) {
                session->failed += session->gpu_video.drain();
            }
            std::fprintf(stderr, "Play Video: %s submitted %u frames, %u failed\n",
                    session->gpu ? session->gpu_video.name() : "x264", session->submitted, session->failed);
        }
        delete session;
        return NV_ENC_SUCCESS;
    }

    Settings requested(const NV_ENC_CONFIG *c, unsigned num, unsigned den) {
        Settings s;
        // Add keyframes when the game asks for none, so players can seek.
        s.gop = c && c->gopLength && c->gopLength < 100000 ? c->gopLength : std::max(1u, 2 * num / den);
        if (c && c->rcParams.rateControlMode == NV_ENC_PARAMS_RC_CONSTQP) {
            // Zero means lossless, which not every encoder has. One looks the same.
            s.qp_p = std::clamp<unsigned>(c->rcParams.constQP.qpInterP, 1, 51);
            s.qp_i = std::clamp<unsigned>(c->rcParams.constQP.qpIntra, 1, 51);
        }
        if (c && c->profileGUID == NV_ENC_H264_PROFILE_BASELINE_GUID) {
            s.profile = 66;
        } else if (c && c->profileGUID == NV_ENC_H264_PROFILE_MAIN_GUID) {
            s.profile = 77;
        }
        return s;
    }

    NVENCSTATUS NVENCAPI init(void *session, NV_ENC_INITIALIZE_PARAMS *p) {
        if (!session || !p || p->encodeGUID != NV_ENC_CODEC_H264_GUID) {
            return NV_ENC_ERR_INVALID_PARAM;
        }
        const auto *c = p->encodeConfig;
        const unsigned num = p->frameRateNum ? p->frameRateNum : 30;
        const unsigned den = p->frameRateDen ? p->frameRateDen : 1;
        const Settings settings = requested(c, num, den);
        auto &s = *static_cast<Session *>(session);
        try {
            s.gpu = s.gpu_video.init(s.device, p->encodeWidth, p->encodeHeight, num, den, settings);
            if (s.gpu || s.video.init(p->encodeWidth, p->encodeHeight, num, den, settings)) {
                std::fprintf(stderr, "Play Video: %s ready, %ux%u at %u/%u FPS, QP P=%u I=%u, profile %u\n",
                        s.gpu ? s.gpu_video.name() : "x264",
                        p->encodeWidth, p->encodeHeight, num, den, settings.qp_p, settings.qp_i, settings.profile);
                return NV_ENC_SUCCESS;
            }
        } catch (const std::bad_alloc &) {
            return NV_ENC_ERR_OUT_OF_MEMORY;
        }
        return NV_ENC_ERR_GENERIC;
    }

    NVENCSTATUS NVENCAPI preset(void *, GUID, GUID, NV_ENC_PRESET_CONFIG *c) {
        if (!c) {
            return NV_ENC_ERR_INVALID_PTR;
        }
        c->presetCfg.gopLength = NVENC_INFINITE_GOPLENGTH;
        c->presetCfg.frameIntervalP = 1;
        c->presetCfg.rcParams.rateControlMode = NV_ENC_PARAMS_RC_CONSTQP;
        c->presetCfg.rcParams.constQP = { 22, 25, 19 };
        return NV_ENC_SUCCESS;
    }

    NVENCSTATUS NVENCAPI preset_ex(void *s, GUID g, GUID id, NV_ENC_TUNING_INFO, NV_ENC_PRESET_CONFIG *p) {
        return preset(s, g, id, p);
    }

    NVENCSTATUS NVENCAPI sequence(void *session, NV_ENC_SEQUENCE_PARAM_PAYLOAD *p) {
        if (!session || !p || !p->spsppsBuffer || !p->outSPSPPSPayloadSize) {
            return NV_ENC_ERR_INVALID_PTR;
        }
        const auto &s = *static_cast<Session *>(session);
        const auto &data = s.gpu ? s.gpu_video.sequence() : s.video.sequence();
        if (data.empty() || data.size() > p->inBufferSize) {
            return NV_ENC_ERR_NOT_ENOUGH_BUFFER;
        }
        std::memcpy(p->spsppsBuffer, data.data(), data.size());
        *p->outSPSPPSPayloadSize = static_cast<uint32_t>(data.size());
        return NV_ENC_SUCCESS;
    }

    NVENCSTATUS NVENCAPI reg(void *, NV_ENC_REGISTER_RESOURCE *r) {
        if (!r || !r->resourceToRegister || r->resourceType != NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX) {
            return NV_ENC_ERR_INVALID_PARAM;
        }
        static_cast<IDirect3DSurface9 *>(r->resourceToRegister)->AddRef();
        r->registeredResource = r->resourceToRegister;
        return NV_ENC_SUCCESS;
    }

    NVENCSTATUS NVENCAPI unreg(void *, NV_ENC_REGISTERED_PTR p) {
        if (p) {
            static_cast<IDirect3DSurface9 *>(p)->Release();
        }
        return NV_ENC_SUCCESS;
    }

    NVENCSTATUS NVENCAPI map(void *, NV_ENC_MAP_INPUT_RESOURCE *m) {
        if (!m || !m->registeredResource) {
            return NV_ENC_ERR_INVALID_PTR;
        }
        m->mappedResource = m->registeredResource;
        m->mappedBufferFmt = NV_ENC_BUFFER_FORMAT_ARGB;
        return NV_ENC_SUCCESS;
    }

    // The game can ask for a frame that's still being encoded.
    void wait_for(void *session, const Frame *frame) {
        auto *s = static_cast<Session *>(session);
        if (s && s->gpu && frame) {
            s->gpu_video.wait(*frame);
        }
    }

    NVENCSTATUS NVENCAPI create(void *, NV_ENC_CREATE_BITSTREAM_BUFFER *p) {
        if (!p) {
            return NV_ENC_ERR_INVALID_PTR;
        }
        p->bitstreamBuffer = new (std::nothrow) Frame;
        return p->bitstreamBuffer ? NV_ENC_SUCCESS : NV_ENC_ERR_OUT_OF_MEMORY;
    }

    NVENCSTATUS NVENCAPI release(void *session, NV_ENC_OUTPUT_PTR buffer) {
        wait_for(session, static_cast<Frame *>(buffer));
        delete static_cast<Frame *>(buffer);
        return NV_ENC_SUCCESS;
    }

    NVENCSTATUS NVENCAPI submit(void *session, NV_ENC_PIC_PARAMS *p) {
        if (!session || !p) {
            return NV_ENC_ERR_INVALID_PARAM;
        }
        auto &s = *static_cast<Session *>(session);
        std::lock_guard<std::mutex> guard(s.lock);
        auto *out = static_cast<Frame *>(p->outputBitstream);
        if (out) {
            wait_for(session, out);
            out->bytes.clear();
        }
        if (!(p->encodePicFlags & NV_ENC_PIC_FLAG_EOS)) {
            if (!p->inputBuffer || !out) {
                return NV_ENC_ERR_INVALID_PARAM;
            }
            const bool idr = (p->encodePicFlags & (NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_FORCEINTRA)) != 0;
            try {
                auto *surface = static_cast<IDirect3DSurface9 *>(p->inputBuffer);
                if (s.gpu) {
                    if (!s.gpu_video.submit(s.device, surface, *out, p->inputTimeStamp, idr, p->completionEvent)) {
                        ++s.failed;
                        return NV_ENC_ERR_GENERIC;
                    }
                    ++s.submitted;
                    // Synchronous clients wait in nvEncLockBitstream. Reuse,
                    // release and end-of-stream also wait for outstanding work.
                    return NV_ENC_SUCCESS;
                }
                const bool read = s.video.read(s.device, surface);
                if (!read || !s.video.encode(*out, p->inputTimeStamp, idr)) {
                    if (!s.failed++) {
                        D3DSURFACE_DESC d {};
                        surface->GetDesc(&d);
                        std::fprintf(stderr, "Play Video: %s failed, %ux%u format %u\n",
                                read ? "encode" : "readback", d.Width, d.Height, static_cast<unsigned>(d.Format));
                    }
                    return NV_ENC_ERR_GENERIC;
                }
                if (!s.submitted++) {
                    std::fprintf(stderr, "Play Video: x264 first frame %zu bytes\n", out->bytes.size());
                }
            } catch (const std::bad_alloc &) {
                return NV_ENC_ERR_OUT_OF_MEMORY;
            }
        } else if (s.gpu) {
            s.gpu_video.drain();
        }
        if (p->completionEvent) {
            SetEvent(p->completionEvent);
        }
        return NV_ENC_SUCCESS;
    }

    NVENCSTATUS NVENCAPI lock(void *session, NV_ENC_LOCK_BITSTREAM *p) {
        if (!p || !p->outputBitstream) {
            return NV_ENC_ERR_INVALID_PARAM;
        }
        auto &frame = *static_cast<Frame *>(p->outputBitstream);
        wait_for(session, &frame);
        p->bitstreamBufferPtr = frame.bytes.data();
        p->bitstreamSizeInBytes = static_cast<uint32_t>(frame.bytes.size());
        p->outputTimeStamp = frame.pts;
        p->pictureType = frame.idr ? NV_ENC_PIC_TYPE_IDR : NV_ENC_PIC_TYPE_P;
        return NV_ENC_SUCCESS;
    }

    NVENCSTATUS NVENCAPI noop(void *, void *) { return NV_ENC_SUCCESS; }
    NVENCSTATUS NVENCAPI event(void *, NV_ENC_EVENT_PARAMS *) { return NV_ENC_SUCCESS; }

    NVENCSTATUS NVENCAPI count(void *, uint32_t *n) {
        if (!n) {
            return NV_ENC_ERR_INVALID_PTR;
        }
        *n = 1;
        return NV_ENC_SUCCESS;
    }

    NVENCSTATUS NVENCAPI formats(void *s, GUID, uint32_t *n) { return count(s, n); }

    NVENCSTATUS NVENCAPI guids(void *s, GUID *out, uint32_t cap, uint32_t *n) {
        if (cap && out) {
            out[0] = NV_ENC_CODEC_H264_GUID;
        }
        return count(s, n);
    }

    NVENCSTATUS NVENCAPI format(void *s, GUID, NV_ENC_BUFFER_FORMAT *out, uint32_t cap, uint32_t *n) {
        if (cap && out) {
            out[0] = NV_ENC_BUFFER_FORMAT_ARGB;
        }
        return count(s, n);
    }

    NVENCSTATUS NVENCAPI caps(void *, GUID, NV_ENC_CAPS_PARAM *p, int *out) {
        if (!p || !out) {
            return NV_ENC_ERR_INVALID_PTR;
        }
        switch (p->capsToQuery) {
            case NV_ENC_CAPS_WIDTH_MAX:
            case NV_ENC_CAPS_HEIGHT_MAX:
                *out = 4096;
                break;
            case NV_ENC_CAPS_ASYNC_ENCODE_SUPPORT:
                *out = 1;
                break;
            default:
                *out = 0;
                break;
        }
        return NV_ENC_SUCCESS;
    }

    const char *NVENCAPI error(void *) { return "Spice2Tux H.264 encoder"; }
}

extern "C" __declspec(dllexport) void WINAPI SpiceEnableRecorder() {
    if (play_video::install_mf_hooks(nullptr, true)) {
        enabled.store(true, std::memory_order_release);
    }
}

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(inst);
        wchar_t mode[5] {};
        // TDJ initializes AAC at stage start even when spice2x blocks NVENC.
        if (GetEnvironmentVariableW(L"SPICE_IIDX_RECORD", mode, 5) == 3 && !wcscmp(mode, L"aac")) {
            play_video::install_mf_hooks(nullptr, false, true);
        } else if (env_enabled()) {
            // Patch bm2dx.dll MF IAT entries before MFStartup/MFTEnumEx run,
            // deferring MFT registration until outside the loader lock.
            play_video::install_mf_hooks(nullptr, false);
        }
    }
    return TRUE;
}

extern "C" __declspec(dllexport) NVENCSTATUS NVENCAPI NvEncodeAPIGetMaxSupportedVersion(uint32_t *v) {
    if (!recorder_enabled()) {
        return NV_ENC_ERR_NO_ENCODE_DEVICE;
    }
    if (!v) {
        return NV_ENC_ERR_INVALID_PTR;
    }
    *v = (9 << 4) | 1;
    return NV_ENC_SUCCESS;
}

extern "C" __declspec(dllexport) NVENCSTATUS NVENCAPI NvEncodeAPICreateInstance(NV_ENCODE_API_FUNCTION_LIST *f) {
    if (!recorder_enabled()) {
        return NV_ENC_ERR_NO_ENCODE_DEVICE;
    }
    if (!f) {
        return NV_ENC_ERR_INVALID_PTR;
    }
    f->nvEncOpenEncodeSession = legacy;
    f->nvEncOpenEncodeSessionEx = open_session;
    f->nvEncDestroyEncoder = destroy;
    f->nvEncGetEncodeGUIDCount = count;
    f->nvEncGetEncodeGUIDs = guids;
    f->nvEncGetInputFormatCount = formats;
    f->nvEncGetInputFormats = format;
    f->nvEncGetEncodeCaps = caps;
    f->nvEncGetEncodePresetConfig = preset;
    f->nvEncGetEncodePresetConfigEx = preset_ex;
    f->nvEncInitializeEncoder = init;
    f->nvEncGetSequenceParams = sequence;
    f->nvEncRegisterResource = reg;
    f->nvEncUnregisterResource = unreg;
    f->nvEncMapInputResource = map;
    f->nvEncUnmapInputResource = noop;
    f->nvEncCreateBitstreamBuffer = create;
    f->nvEncDestroyBitstreamBuffer = release;
    f->nvEncRegisterAsyncEvent = event;
    f->nvEncUnregisterAsyncEvent = event;
    f->nvEncEncodePicture = submit;
    f->nvEncLockBitstream = lock;
    f->nvEncUnlockBitstream = noop;
    f->nvEncGetLastErrorString = error;
    return NV_ENC_SUCCESS;
}
