// Standalone drop-in DirectSound DMO COM server (dsdmo.dll) for Wine.
//
// Wine's registry maps all 9 GUID_DSFX_STANDARD_* CLSIDs to
// C:\windows\system32\dsdmo.dll, whose built-in Wine implementation negotiates
// formats yet returns E_NOTIMPL from IMediaObjectInPlace::Process.
//
// Symlinking this DLL into a prefix's system32 (or syswow64 for 32-bit games)
// with WINEDLLOVERRIDES="dsdmo=n,b" enables full in-place DirectSound FX
// processing for IIDX, SDVX, and any other DirectSound DMO consumer under Wine
// with zero spice2x hooks or registry edits.
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <mmreg.h>
#include <initguid.h>
#include <dmo.h>
#include <uuids.h>

#include "dsdmo_dsp.h"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <new>
#include <type_traits>

namespace spice_dsdmo {
    namespace {
        std::atomic<LONG> active_objects { 0 };
        std::atomic<LONG> server_locks { 0 };

        struct Stats {
            const char *name;
            std::atomic<unsigned> created {};
            std::atomic<unsigned> processing {};
            std::atomic<unsigned> changed {};
        };

        Stats effect_stats[] {
            {"ParamEq"}, {"Compressor"}, {"Gargle"}, {"Chorus"}, {"Flanger"},
            {"Echo"}, {"Distortion"}, {"WavesReverb"}, {"I3DL2Reverb"}
        };

        class Media : public IMediaObject, public IMediaObjectInPlace {
            IMediaBuffer *pending = nullptr;
            bool configured[2] {};
            bool processed = false;
            WAVEFORMATEXTENSIBLE format {};
            DWORD format_size = 0;

            void clear_pending() {
                if (pending) {
                    pending->Release();
                    pending = nullptr;
                }
            }

            virtual void initialize() = 0;
            virtual void render(BYTE *data, DWORD size) = 0;

            HRESULT negotiate(DWORD index, const DMO_MEDIA_TYPE *type, DWORD flags, unsigned side) {
                if (index) {
                    return DMO_E_INVALIDSTREAMINDEX;
                }
                if (flags & DMO_SET_TYPEF_CLEAR) {
                    configured[side] = false;
                    clear_pending();
                    return S_OK;
                }
                if (!type || !type->pbFormat || type->cbFormat < 16) {
                    return DMO_E_INVALIDTYPE;
                }
                WAVEFORMATEXTENSIBLE value {};
                const DWORD size = std::min<DWORD>(sizeof(value), type->cbFormat);
                std::memcpy(&value, type->pbFormat, size);
                auto &w = value.Format;
                WORD tag = w.wFormatTag;
                if (tag == WAVE_FORMAT_EXTENSIBLE && size == sizeof(value)) {
                    if (value.SubFormat == MEDIASUBTYPE_IEEE_FLOAT) {
                        tag = WAVE_FORMAT_IEEE_FLOAT;
                    }
                    if (value.SubFormat == MEDIASUBTYPE_PCM) {
                        tag = WAVE_FORMAT_PCM;
                    }
                }
                if (!w.nChannels || w.nChannels > max_channels ||
                        w.nSamplesPerSec < 8000 || w.nSamplesPerSec > 192000 ||
                        w.nBlockAlign != w.nChannels * w.wBitsPerSample / 8 ||
                        !((tag == WAVE_FORMAT_IEEE_FLOAT && w.wBitsPerSample == 32) ||
                          (tag == WAVE_FORMAT_PCM && (w.wBitsPerSample == 16 || w.wBitsPerSample == 32)))) {
                    return DMO_E_TYPE_NOT_ACCEPTED;
                }
                if (configured[1 - side] && (w.nChannels != format.Format.nChannels ||
                        w.nSamplesPerSec != format.Format.nSamplesPerSec || tag != encoding ||
                        w.wBitsPerSample != format.Format.wBitsPerSample)) {
                    return DMO_E_TYPE_NOT_ACCEPTED;
                }
                if (!(flags & DMO_SET_TYPEF_TEST_ONLY)) {
                    if (!configured[1 - side]) {
                        format = value;
                        format_size = size;
                        encoding = tag;
                        try {
                            initialize();
                        } catch (const std::bad_alloc &) {
                            return E_OUTOFMEMORY;
                        }
                    }
                    configured[side] = true;
                }
                return S_OK;
            }

            HRESULT current(DWORD i, DMO_MEDIA_TYPE *out, unsigned side) {
                if (i) {
                    return DMO_E_INVALIDSTREAMINDEX;
                }
                if (!out) {
                    return E_POINTER;
                }
                if (!configured[side]) {
                    return DMO_E_TYPE_NOT_SET;
                }
                auto *copy = static_cast<BYTE *>(CoTaskMemAlloc(format_size));
                if (!copy) {
                    return E_OUTOFMEMORY;
                }
                std::memcpy(copy, &format, format_size);
                *out = {
                    MEDIATYPE_Audio,
                    encoding == WAVE_FORMAT_PCM ? MEDIASUBTYPE_PCM : MEDIASUBTYPE_IEEE_FLOAT,
                    TRUE,
                    FALSE,
                    format.Format.nBlockAlign,
                    FORMAT_WaveFormatEx,
                    nullptr,
                    format_size,
                    copy
                };
                return S_OK;
            }

        protected:
            Stats &stat;
            WORD encoding = 0;

            const WAVEFORMATEX &wave() const { return format.Format; }
            explicit Media(Stats &s) : stat(s) { ++active_objects; }
            virtual ~Media() {
                clear_pending();
                --active_objects;
            }

        public:
            STDMETHODIMP GetStreamCount(DWORD *in, DWORD *out) override {
                if (!in || !out) {
                    return E_POINTER;
                }
                *in = 1;
                *out = 1;
                return S_OK;
            }
            STDMETHODIMP GetInputStreamInfo(DWORD i, DWORD *flags) override {
                if (!flags) {
                    return E_POINTER;
                }
                *flags = 0;
                return i ? DMO_E_INVALIDSTREAMINDEX : S_OK;
            }
            STDMETHODIMP GetOutputStreamInfo(DWORD i, DWORD *flags) override {
                return GetInputStreamInfo(i, flags);
            }
            STDMETHODIMP GetInputType(DWORD, DWORD, DMO_MEDIA_TYPE *) override {
                return DMO_E_NO_MORE_ITEMS;
            }
            STDMETHODIMP GetOutputType(DWORD i, DWORD n, DMO_MEDIA_TYPE *t) override {
                return n ? DMO_E_NO_MORE_ITEMS : current(i, t, 0);
            }
            STDMETHODIMP SetInputType(DWORD i, const DMO_MEDIA_TYPE *t, DWORD f) override {
                return negotiate(i, t, f, 0);
            }
            STDMETHODIMP SetOutputType(DWORD i, const DMO_MEDIA_TYPE *t, DWORD f) override {
                return negotiate(i, t, f, 1);
            }
            STDMETHODIMP GetInputCurrentType(DWORD i, DMO_MEDIA_TYPE *t) override {
                return current(i, t, 0);
            }
            STDMETHODIMP GetOutputCurrentType(DWORD i, DMO_MEDIA_TYPE *t) override {
                return current(i, t, 1);
            }
            STDMETHODIMP GetInputSizeInfo(DWORD i, DWORD *size, DWORD *ahead, DWORD *align) override {
                if (ahead) {
                    *ahead = 0;
                }
                return GetOutputSizeInfo(i, size, align);
            }
            STDMETHODIMP GetOutputSizeInfo(DWORD i, DWORD *size, DWORD *align) override {
                if (i) {
                    return DMO_E_INVALIDSTREAMINDEX;
                }
                if (!size || !align) {
                    return E_POINTER;
                }
                *size = wave().nBlockAlign;
                *align = 1;
                return *size ? S_OK : DMO_E_TYPE_NOT_SET;
            }
            STDMETHODIMP GetInputMaxLatency(DWORD i, REFERENCE_TIME *t) override {
                return i ? DMO_E_INVALIDSTREAMINDEX : GetLatency(t);
            }
            STDMETHODIMP SetInputMaxLatency(DWORD, REFERENCE_TIME) override { return S_OK; }
            STDMETHODIMP Flush() override {
                clear_pending();
                if (configured[0] || configured[1]) {
                    try {
                        initialize();
                    } catch (const std::bad_alloc &) {
                        return E_OUTOFMEMORY;
                    }
                }
                return S_OK;
            }
            STDMETHODIMP Discontinuity(DWORD) override { return S_OK; }
            STDMETHODIMP AllocateStreamingResources() override { return S_OK; }
            STDMETHODIMP FreeStreamingResources() override { return Flush(); }
            STDMETHODIMP GetInputStatus(DWORD i, DWORD *flags) override {
                if (!flags) {
                    return E_POINTER;
                }
                *flags = pending ? 0 : DMO_INPUT_STATUSF_ACCEPT_DATA;
                return i ? DMO_E_INVALIDSTREAMINDEX : S_OK;
            }
            STDMETHODIMP ProcessInput(DWORD i, IMediaBuffer *input, DWORD, REFERENCE_TIME, REFERENCE_TIME) override {
                if (i) {
                    return DMO_E_INVALIDSTREAMINDEX;
                }
                if (!input) {
                    return E_POINTER;
                }
                if (pending) {
                    return DMO_E_NOTACCEPTING;
                }
                input->AddRef();
                pending = input;
                return S_OK;
            }
            STDMETHODIMP ProcessOutput(DWORD, DWORD count, DMO_OUTPUT_DATA_BUFFER *out, DWORD *status) override {
                if (!out || count != 1 || !out->pBuffer) {
                    return E_INVALIDARG;
                }
                if (status) {
                    *status = 0;
                }
                out->dwStatus = 0;
                if (!pending) {
                    return S_FALSE;
                }
                IMediaBuffer *input = pending;
                pending = nullptr;
                BYTE *src = nullptr;
                BYTE *dst = nullptr;
                DWORD size = 0;
                DWORD capacity = 0;
                HRESULT hr = E_FAIL;
                if (SUCCEEDED(input->GetBufferAndLength(&src, &size)) &&
                        SUCCEEDED(out->pBuffer->GetMaxLength(&capacity)) && capacity >= size &&
                        SUCCEEDED(out->pBuffer->GetBufferAndLength(&dst, nullptr))) {
                    std::memmove(dst, src, size);
                    hr = Process(size, dst, 0, 0);
                    if (SUCCEEDED(hr)) {
                        hr = out->pBuffer->SetLength(size);
                    }
                }
                input->Release();
                return hr;
            }
            STDMETHODIMP Lock(LONG) override { return S_OK; }
            STDMETHODIMP Clone(IMediaObjectInPlace **) override { return E_NOTIMPL; }
            STDMETHODIMP GetLatency(REFERENCE_TIME *t) override {
                if (!t) {
                    return E_POINTER;
                }
                *t = 0;
                return S_OK;
            }
            STDMETHODIMP Process(ULONG size, BYTE *data, REFERENCE_TIME, DWORD flags) override {
                if (!configured[0]) {
                    return DMO_E_TYPE_NOT_SET;
                }
                if (!data || size % wave().nBlockAlign != 0) {
                    return E_INVALIDARG;
                }
                if (flags & DMO_INPLACE_ZERO) {
                    std::memset(data, 0, size);
                }
                {
                    const FlushDenormals flush;
                    render(data, size);
                }
                if (!processed && size) {
                    ++stat.processing;
                    processed = true;
                }
                return S_OK;
            }
        };

        template<class Interface, class Dsp>
        class Object : public Media, public Interface {
            using Params = std::remove_const_t<decltype(Dsp::defaults)>;
            const IID &iid;
            std::atomic<ULONG> refs { 1 };
            Dsp dsp;
            std::mutex guard;
            Params parameters = Dsp::defaults;
            std::atomic<bool> dirty { true };
            bool changed = false;

            void initialize() override {
                dsp.channels = wave().nChannels;
                // DirectSound keeps both delay paths even for mono buffers.
                if constexpr (std::is_base_of_v<Delay, Dsp> || std::is_same_v<Dsp, Waves>) {
                    if (dsp.channels == 1) {
                        dsp.channels = 2;
                    }
                }
                dsp.rate = wave().nSamplesPerSec;
                if constexpr (std::is_same_v<Dsp, Compressor> || std::is_same_v<Dsp, Distortion>) {
                    dsp.integer_input = encoding == WAVE_FORMAT_PCM;
                }
                dsp.reset();
                std::lock_guard<std::mutex> lock(guard);
                dsp.set(parameters);
                dirty = false;
            }

            template<typename Sample>
            void apply(BYTE *data, DWORD bytes) {
                constexpr double scale = std::is_same_v<Sample, float> ? 1.0
                    : (sizeof(Sample) == 2 ? 32768.0 : 2147483648.0);
                const unsigned channels = wave().nChannels;
                for (DWORD pos = 0; pos < bytes; pos += wave().nBlockAlign) {
                    float frame[max_channels] {};
                    for (unsigned i = 0; i < channels; ++i) {
                        Sample value {};
                        std::memcpy(&value, data + pos + i * sizeof(Sample), sizeof(value));
                        frame[i] = finite_or_zero(static_cast<float>(value / scale));
                    }
                    if (channels != dsp.channels) {
                        frame[1] = frame[0];
                    }
                    dsp.frame(frame);
                    if (channels != dsp.channels) {
                        frame[0] = 0.5f * (frame[0] + frame[1]);
                    }
                    for (unsigned i = 0; i < channels; ++i) {
                        Sample value {};
                        if constexpr (std::is_same_v<Sample, float>) {
                            value = frame[i];
                        } else {
                            value = static_cast<Sample>(std::clamp(frame[i] * scale, -scale, scale - 1.0));
                        }
                        std::memcpy(data + pos + i * sizeof(Sample), &value, sizeof(value));
                    }
                }
            }

            void render(BYTE *data, DWORD bytes) override {
                if (dirty.load(std::memory_order_acquire)) {
                    // Defer a concurrent knob update by one block rather than
                    // blocking the audio thread on the UI mutex.
                    std::unique_lock<std::mutex> lock(guard, std::try_to_lock);
                    if (lock) {
                        const auto copy = parameters;
                        dirty = false;
                        lock.unlock();
                        dsp.set(copy);
                    }
                }
                if (encoding == WAVE_FORMAT_IEEE_FLOAT) {
                    apply<float>(data, bytes);
                } else if (wave().wBitsPerSample == 16) {
                    apply<int16_t>(data, bytes);
                } else {
                    apply<int32_t>(data, bytes);
                }
            }

        public:
            Object(Stats &s, const IID &effect) : Media(s), iid(effect) {}

            STDMETHODIMP QueryInterface(REFIID id, void **out) override {
                if (!out) {
                    return E_POINTER;
                }
                *out = nullptr;
                if (id == IID_IUnknown || id == IID_IMediaObject) {
                    *out = static_cast<IMediaObject *>(this);
                } else if (id == IID_IMediaObjectInPlace) {
                    *out = static_cast<IMediaObjectInPlace *>(this);
                } else if (id == iid) {
                    *out = static_cast<Interface *>(this);
                } else {
                    return E_NOINTERFACE;
                }
                AddRef();
                return S_OK;
            }

            ULONG STDMETHODCALLTYPE AddRef() override { return ++refs; }

            ULONG STDMETHODCALLTYPE Release() override {
                const ULONG left = --refs;
                if (!left) {
                    delete this;
                }
                return left;
            }

            STDMETHODIMP SetAllParameters(const Params *p) override {
                if (!p) {
                    return E_POINTER;
                }
                if constexpr (std::is_same_v<Dsp, Compressor>) {
                    if (!std::isfinite(p->fAttack) || !std::isfinite(p->fRelease) ||
                            !std::isfinite(p->fGain) || !std::isfinite(p->fThreshold) ||
                            !std::isfinite(p->fRatio) || !std::isfinite(p->fPredelay)) {
                        return E_INVALIDARG;
                    }
                } else if constexpr (std::is_same_v<Dsp, Distortion>) {
                    if (!std::isfinite(p->fEdge) || !std::isfinite(p->fGain) ||
                            !std::isfinite(p->fPreLowpassCutoff) ||
                            !std::isfinite(p->fPostEQCenterFrequency) ||
                            !std::isfinite(p->fPostEQBandwidth)) {
                        return E_INVALIDARG;
                    }
                } else if constexpr (std::is_same_v<Dsp, Room>) {
                    if (!std::isfinite(p->flReflectionsDelay) || !std::isfinite(p->flReverbDelay) ||
                            !std::isfinite(p->flHFReference) || !std::isfinite(p->flDiffusion) ||
                            !std::isfinite(p->flDecayTime) || !std::isfinite(p->flDecayHFRatio) ||
                            !std::isfinite(p->flDensity)) {
                        return E_INVALIDARG;
                    }
                } else if constexpr (std::is_same_v<Dsp, Waves>) {
                    if (!std::isfinite(p->fReverbTime) || !std::isfinite(p->fHighFreqRTRatio) ||
                            !std::isfinite(p->fInGain) || !std::isfinite(p->fReverbMix)) {
                        return E_INVALIDARG;
                    }
                } else if constexpr (std::is_same_v<Dsp, Echo>) {
                    if (!std::isfinite(p->fLeftDelay) || !std::isfinite(p->fRightDelay) ||
                            !std::isfinite(p->fFeedback) || !std::isfinite(p->fWetDryMix)) {
                        return E_INVALIDARG;
                    }
                } else if constexpr (std::is_base_of_v<Delay, Dsp>) {
                    if (!std::isfinite(p->fDelay) || !std::isfinite(p->fDepth) ||
                            !std::isfinite(p->fFrequency) || !std::isfinite(p->fFeedback) ||
                            !std::isfinite(p->fWetDryMix)) {
                        return E_INVALIDARG;
                    }
                } else if constexpr (std::is_same_v<Dsp, Equalizer>) {
                    if (!std::isfinite(p->fCenter) || !std::isfinite(p->fBandwidth) ||
                            !std::isfinite(p->fGain)) {
                        return E_INVALIDARG;
                    }
                }
                std::lock_guard<std::mutex> lock(guard);
                if (std::memcmp(&parameters, p, sizeof(*p)) == 0) {
                    return S_OK;
                }
                parameters = *p;
                dirty = true;
                if (!changed) {
                    ++stat.changed;
                    changed = true;
                }
                return S_OK;
            }

            STDMETHODIMP GetAllParameters(Params *p) override {
                if (!p) {
                    return E_POINTER;
                }
                std::lock_guard<std::mutex> lock(guard);
                *p = parameters;
                return S_OK;
            }
        };

        class I3DL2Object final : public Object<IDirectSoundFXI3DL2Reverb, Room> {
        public:
            using Object::Object;
            STDMETHODIMP SetPreset(DWORD) override { return E_NOTIMPL; }
            STDMETHODIMP GetPreset(DWORD *) override { return E_NOTIMPL; }
            STDMETHODIMP SetQuality(LONG) override { return E_NOTIMPL; }
            STDMETHODIMP GetQuality(LONG *) override { return E_NOTIMPL; }
        };

        template<class Impl>
        HRESULT make(Stats &stats, const IID &effect, REFIID iid, void **out) {
            auto *object = new (std::nothrow) Impl(stats, effect);
            if (!object) {
                return E_OUTOFMEMORY;
            }
            const HRESULT hr = object->QueryInterface(iid, out);
            if (SUCCEEDED(hr)) {
                ++stats.created;
            }
            object->Release();
            return hr;
        }

        using Creator = HRESULT (*)(REFIID iid, void **out);

        HRESULT create_parameq(REFIID iid, void **out) {
            return make<Object<IDirectSoundFXParamEq, Equalizer>>(effect_stats[0], IID_IDirectSoundFXParamEq, iid, out);
        }
        HRESULT create_compressor(REFIID iid, void **out) {
            return make<Object<IDirectSoundFXCompressor, Compressor>>(effect_stats[1], IID_IDirectSoundFXCompressor, iid, out);
        }
        HRESULT create_gargle(REFIID iid, void **out) {
            return make<Object<IDirectSoundFXGargle, Gargle>>(effect_stats[2], IID_IDirectSoundFXGargle, iid, out);
        }
        HRESULT create_chorus(REFIID iid, void **out) {
            return make<Object<IDirectSoundFXChorus, Modulation<DSFXChorus>>>(effect_stats[3], IID_IDirectSoundFXChorus, iid, out);
        }
        HRESULT create_flanger(REFIID iid, void **out) {
            return make<Object<IDirectSoundFXFlanger, Modulation<DSFXFlanger>>>(effect_stats[4], IID_IDirectSoundFXFlanger, iid, out);
        }
        HRESULT create_echo(REFIID iid, void **out) {
            return make<Object<IDirectSoundFXEcho, Echo>>(effect_stats[5], IID_IDirectSoundFXEcho, iid, out);
        }
        HRESULT create_distortion(REFIID iid, void **out) {
            return make<Object<IDirectSoundFXDistortion, Distortion>>(effect_stats[6], IID_IDirectSoundFXDistortion, iid, out);
        }
        HRESULT create_waves(REFIID iid, void **out) {
            return make<Object<IDirectSoundFXWavesReverb, Waves>>(effect_stats[7], IID_IDirectSoundFXWavesReverb, iid, out);
        }
        HRESULT create_i3dl2(REFIID iid, void **out) {
            return make<I3DL2Object>(effect_stats[8], IID_IDirectSoundFXI3DL2Reverb, iid, out);
        }

        class Factory final : public IClassFactory {
            Creator creator;
            std::atomic<ULONG> refs { 1 };

        public:
            explicit Factory(Creator fn) : creator(fn) { ++active_objects; }
            ~Factory() { --active_objects; }

            STDMETHODIMP QueryInterface(REFIID iid, void **out) override {
                if (!out) {
                    return E_POINTER;
                }
                *out = nullptr;
                if (iid != IID_IUnknown && iid != IID_IClassFactory) {
                    return E_NOINTERFACE;
                }
                *out = static_cast<IClassFactory *>(this);
                AddRef();
                return S_OK;
            }

            ULONG STDMETHODCALLTYPE AddRef() override { return ++refs; }

            ULONG STDMETHODCALLTYPE Release() override {
                const ULONG left = --refs;
                if (!left) {
                    delete this;
                }
                return left;
            }

            STDMETHODIMP CreateInstance(IUnknown *outer, REFIID iid, void **out) override {
                if (!out) {
                    return E_POINTER;
                }
                *out = nullptr;
                if (outer) {
                    return CLASS_E_NOAGGREGATION;
                }
                return creator(iid, out);
            }

            STDMETHODIMP LockServer(BOOL lock) override {
                if (lock) {
                    ++server_locks;
                } else {
                    --server_locks;
                }
                return S_OK;
            }
        };

        Creator lookup_creator(REFCLSID clsid) {
            if (clsid == GUID_DSFX_STANDARD_PARAMEQ) return create_parameq;
            if (clsid == GUID_DSFX_STANDARD_COMPRESSOR) return create_compressor;
            if (clsid == GUID_DSFX_STANDARD_GARGLE) return create_gargle;
            if (clsid == GUID_DSFX_STANDARD_CHORUS) return create_chorus;
            if (clsid == GUID_DSFX_STANDARD_FLANGER) return create_flanger;
            if (clsid == GUID_DSFX_STANDARD_ECHO) return create_echo;
            if (clsid == GUID_DSFX_STANDARD_DISTORTION) return create_distortion;
            if (clsid == GUID_DSFX_WAVES_REVERB) return create_waves;
            if (clsid == GUID_DSFX_STANDARD_I3DL2REVERB) return create_i3dl2;
            return nullptr;
        }
    }
}

extern "C" HRESULT __declspec(dllexport) WINAPI DllGetClassObject(
        REFCLSID clsid, REFIID iid, LPVOID *out) {
    if (!out) {
        return E_POINTER;
    }
    *out = nullptr;
    const auto creator = spice_dsdmo::lookup_creator(clsid);
    if (!creator) {
        return CLASS_E_CLASSNOTAVAILABLE;
    }
    auto *factory = new (std::nothrow) spice_dsdmo::Factory(creator);
    if (!factory) {
        return E_OUTOFMEMORY;
    }
    const HRESULT hr = factory->QueryInterface(iid, out);
    factory->Release();
    return hr;
}

extern "C" HRESULT __declspec(dllexport) WINAPI DllCanUnloadNow() {
    return (spice_dsdmo::active_objects.load() == 0 && spice_dsdmo::server_locks.load() == 0)
        ? S_OK : S_FALSE;
}

extern "C" HRESULT __declspec(dllexport) WINAPI DllRegisterServer() {
    return S_OK;
}

extern "C" HRESULT __declspec(dllexport) WINAPI DllUnregisterServer() {
    return S_OK;
}

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID reserved) {
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(inst);
    } else if (reason == DLL_PROCESS_DETACH && !reserved) {
        for (const auto &s : spice_dsdmo::effect_stats) {
            const unsigned c = s.created.load();
            if (c) {
                std::fprintf(stderr, "dsdmo: %s instances=%u processing=%u changed=%u\n",
                        s.name, c, s.processing.load(), s.changed.load());
            }
        }
    }
    return TRUE;
}
