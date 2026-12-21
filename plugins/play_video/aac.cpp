// Process-local, synchronous PCM to AAC-LC transform for IIDX Play Video.
// Wine's media sink receives compressed samples through the normal MF API.
#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mftransform.h>
#include <mferror.h>
#include <wrl/client.h>
#include <algorithm>
#include <atomic>
#include <cstring>
#include <deque>
#include <new>
#include <vector>
extern "C" {
#include <libavcodec/avcodec.h>
}

namespace {
    using Microsoft::WRL::ComPtr;
    constexpr unsigned block = 1024;
    constexpr unsigned max_packet = 4096;

    class Audio final : public IMFTransform {
        std::atomic<ULONG> refs {1};
        ComPtr<IMFMediaType> input, output;
        ComPtr<IMFAttributes> attrs;
        AVCodecContext *codec = nullptr;
        AVFrame *frame = nullptr;
        AVPacket *packet = nullptr;
        unsigned filled = 0, rate = 0, channels = 0;
        int64_t origin = 0, sent = 0, received = 0;
        std::deque<std::vector<BYTE>> packets;
        bool drained = false;

        void reset() {
            av_packet_free(&packet);
            av_frame_free(&frame);
            avcodec_free_context(&codec);
            filled = 0;
            origin = sent = received = 0;
            drained = false;
            packets.clear();
        }
        HRESULT configure() {
            reset();
            if (!input || !output) return S_OK;
            if (MFGetAttributeUINT32(input.Get(), MF_MT_AUDIO_SAMPLES_PER_SECOND, 0) != rate ||
                MFGetAttributeUINT32(input.Get(), MF_MT_AUDIO_NUM_CHANNELS, 0) != channels)
                return MF_E_INVALIDMEDIATYPE;
            auto *encoder = avcodec_find_encoder(AV_CODEC_ID_AAC);
            if (!encoder) return E_FAIL;
            codec = avcodec_alloc_context3(encoder);
            frame = av_frame_alloc();
            packet = av_packet_alloc();
            if (!codec || !frame || !packet) return E_OUTOFMEMORY;
            codec->sample_rate = rate;
            codec->time_base = {1, static_cast<int>(rate)};
            codec->bit_rate = 8 * MFGetAttributeUINT32(output.Get(), MF_MT_AUDIO_AVG_BYTES_PER_SECOND, 20000);
            codec->sample_fmt = AV_SAMPLE_FMT_FLTP;
            codec->flags |= AV_CODEC_FLAG_GLOBAL_HEADER;
            av_channel_layout_default(&codec->ch_layout, channels);
            if (avcodec_open2(codec, encoder, nullptr) < 0 || codec->frame_size != block)
                return MF_E_INVALIDMEDIATYPE;
            frame->format = codec->sample_fmt;
            frame->sample_rate = rate;
            frame->nb_samples = block;
            if (av_channel_layout_copy(&frame->ch_layout, &codec->ch_layout) < 0 ||
                    av_frame_get_buffer(frame, 0) < 0) return E_OUTOFMEMORY;
            return S_OK;
        }
        HRESULT encode(AVFrame *next) {
            if (next) next->pts = sent;
            if (avcodec_send_frame(codec, next) < 0) return E_FAIL;
            if (next) sent += block;
            filled = 0;
            for (;;) {
                auto status = avcodec_receive_packet(codec, packet);
                if (status == AVERROR(EAGAIN) || status == AVERROR_EOF) return S_OK;
                if (status < 0 || packet->size <= 0 || packet->size > static_cast<int>(max_packet))
                    return E_FAIL;
                // The native encoder has one frame of priming. MP4 starts at
                // the first actual audio sample, in Media Foundation ticks.
                if (packet->pts >= 0) {
                    if (packets.size() >= 512) return MF_E_NOTACCEPTING;
                    try { packets.emplace_back(packet->data, packet->data + packet->size); }
                    catch (const std::bad_alloc &) { return E_OUTOFMEMORY; }
                }
                av_packet_unref(packet);
            }
        }
        HRESULT feed(const int16_t *src, DWORD count) {
            while (count) {
                if (!filled && av_frame_make_writable(frame) < 0) return E_OUTOFMEMORY;
                unsigned n = std::min<unsigned>(count, block - filled);
                for (unsigned c = 0; c < channels; ++c) {
                    auto *dst = reinterpret_cast<float *>(frame->data[c]) + filled;
                    for (unsigned i = 0; i < n; ++i)
                        dst[i] = src ? src[i * channels + c] / 32768.f : 0.f;
                }
                if (src) src += n * channels;
                count -= n;
                filled += n;
                if (filled == block) {
                    HRESULT hr = encode(frame);
                    if (FAILED(hr)) return hr;
                }
            }
            return S_OK;
        }
        HRESULT set_type(bool pcm, DWORD id, IMFMediaType *type, DWORD flags) {
            if (id) return MF_E_INVALIDSTREAMNUMBER;
            if (flags & ~MFT_SET_TYPE_TEST_ONLY) return E_INVALIDARG;
            auto &target = pcm ? input : output;
            if (!type) {
                if (!flags) { target.Reset(); reset(); }
                return S_OK;
            }
            GUID major {}, sub {};
            type->GetGUID(MF_MT_MAJOR_TYPE, &major);
            type->GetGUID(MF_MT_SUBTYPE, &sub);
            auto hz = MFGetAttributeUINT32(type, MF_MT_AUDIO_SAMPLES_PER_SECOND, 0);
            auto n = MFGetAttributeUINT32(type, MF_MT_AUDIO_NUM_CHANNELS, 0);
            if (major != MFMediaType_Audio || sub != (pcm ? MFAudioFormat_PCM : MFAudioFormat_AAC) ||
                MFGetAttributeUINT32(type, MF_MT_AUDIO_BITS_PER_SAMPLE, 16) != 16 ||
                (hz != 44100 && hz != 48000) || (n != 1 && n != 2)) return MF_E_INVALIDMEDIATYPE;
            if (flags) return S_OK;
            ComPtr<IMFMediaType> copy;
            HRESULT hr = MFCreateMediaType(&copy);
            if (FAILED(hr) || FAILED(hr = type->CopyAllItems(copy.Get()))) return hr;
            if (!pcm) {
                rate = hz;
                channels = n;
                // HEAACWAVEINFO fields after WAVEFORMATEX, then a 2-byte AudioSpecificConfig.
                BYTE data[14] = {0, 0, 0x29};
                data[12] = (2 << 3) | ((hz == 44100 ? 4 : 3) >> 1);
                data[13] = (hz == 48000 ? 0x80 : 0) | (n << 3);
                copy->SetUINT32(MF_MT_AAC_PAYLOAD_TYPE, 0);
                copy->SetUINT32(MF_MT_AAC_AUDIO_PROFILE_LEVEL_INDICATION, 0x29);
                copy->SetBlob(MF_MT_USER_DATA, data, sizeof(data));
            }
            target = copy;
            hr = configure();
            if (FAILED(hr)) { reset(); target.Reset(); }
            return hr;
        }
        ~Audio() { reset(); }
    public:
        Audio() {
            if (SUCCEEDED(MFCreateAttributes(&attrs, 1))) attrs->SetUINT32(MF_TRANSFORM_ASYNC, FALSE);
        }
        STDMETHODIMP QueryInterface(REFIID id, void **out) override {
            if (!out) return E_POINTER;
            *out = nullptr;
            if (id != IID_IUnknown && id != IID_IMFTransform) return E_NOINTERFACE;
            *out = static_cast<IMFTransform *>(this);
            AddRef();
            return S_OK;
        }
        ULONG STDMETHODCALLTYPE AddRef() override { return ++refs; }
        ULONG STDMETHODCALLTYPE Release() override {
            auto n = --refs;
            if (!n) delete this;
            return n;
        }
        STDMETHODIMP GetStreamLimits(DWORD *a, DWORD *b, DWORD *c, DWORD *d) override {
            if (!a || !b || !c || !d) return E_POINTER;
            *a = *b = *c = *d = 1;
            return S_OK;
        }
        STDMETHODIMP GetStreamCount(DWORD *in, DWORD *out) override {
            if (!in || !out) return E_POINTER;
            *in = *out = 1;
            return S_OK;
        }
        STDMETHODIMP GetStreamIDs(DWORD, DWORD *, DWORD, DWORD *) override { return E_NOTIMPL; }
        STDMETHODIMP GetInputStreamInfo(DWORD id, MFT_INPUT_STREAM_INFO *info) override {
            if (!info) return E_POINTER;
            if (id) return MF_E_INVALIDSTREAMNUMBER;
            *info = {};
            info->dwFlags = MFT_INPUT_STREAM_DOES_NOT_ADDREF;
            info->cbSize = 2 * channels;
            return S_OK;
        }
        STDMETHODIMP GetOutputStreamInfo(DWORD id, MFT_OUTPUT_STREAM_INFO *info) override {
            if (!info) return E_POINTER;
            if (id) return MF_E_INVALIDSTREAMNUMBER;
            *info = {};
            info->dwFlags = MFT_OUTPUT_STREAM_WHOLE_SAMPLES | MFT_OUTPUT_STREAM_SINGLE_SAMPLE_PER_BUFFER;
            info->cbSize = max_packet;
            return S_OK;
        }
        STDMETHODIMP GetAttributes(IMFAttributes **out) override {
            return attrs && out ? attrs.CopyTo(out) : E_FAIL;
        }
        STDMETHODIMP GetInputStreamAttributes(DWORD, IMFAttributes **) override { return E_NOTIMPL; }
        STDMETHODIMP GetOutputStreamAttributes(DWORD, IMFAttributes **) override { return E_NOTIMPL; }
        STDMETHODIMP DeleteInputStream(DWORD) override { return E_NOTIMPL; }
        STDMETHODIMP AddInputStreams(DWORD, DWORD *) override { return E_NOTIMPL; }
        STDMETHODIMP GetInputAvailableType(DWORD, DWORD, IMFMediaType **) override { return E_NOTIMPL; }
        STDMETHODIMP GetOutputAvailableType(DWORD, DWORD, IMFMediaType **) override { return E_NOTIMPL; }
        STDMETHODIMP SetInputType(DWORD id, IMFMediaType *t, DWORD f) override { return set_type(true, id, t, f); }
        STDMETHODIMP SetOutputType(DWORD id, IMFMediaType *t, DWORD f) override { return set_type(false, id, t, f); }
        STDMETHODIMP GetInputCurrentType(DWORD id, IMFMediaType **t) override {
            return !id && t && input ? input.CopyTo(t) : MF_E_TRANSFORM_TYPE_NOT_SET;
        }
        STDMETHODIMP GetOutputCurrentType(DWORD id, IMFMediaType **t) override {
            return !id && t && output ? output.CopyTo(t) : MF_E_TRANSFORM_TYPE_NOT_SET;
        }
        STDMETHODIMP GetInputStatus(DWORD, DWORD *s) override {
            if (!s) return E_POINTER;
            *s = codec && !drained && packets.empty() ? MFT_INPUT_STATUS_ACCEPT_DATA : 0;
            return S_OK;
        }
        STDMETHODIMP GetOutputStatus(DWORD *s) override {
            if (!s) return E_POINTER;
            *s = packets.empty() ? 0 : MFT_OUTPUT_STATUS_SAMPLE_READY;
            return S_OK;
        }
        STDMETHODIMP SetOutputBounds(LONGLONG, LONGLONG) override { return E_NOTIMPL; }
        STDMETHODIMP ProcessEvent(DWORD, IMFMediaEvent *) override { return E_NOTIMPL; }
        STDMETHODIMP ProcessMessage(MFT_MESSAGE_TYPE msg, ULONG_PTR) override {
            if (msg == MFT_MESSAGE_COMMAND_FLUSH ||
                    (msg == MFT_MESSAGE_NOTIFY_START_OF_STREAM && drained)) {
                auto hr = configure();
                if (FAILED(hr)) reset();
                return hr;
            }
            if (msg == MFT_MESSAGE_COMMAND_DRAIN && codec && !drained) {
                if (filled && FAILED(feed(nullptr, block - filled))) return E_FAIL;
                drained = true;
                return encode(nullptr);
            }
            return S_OK;
        }
        STDMETHODIMP ProcessInput(DWORD id, IMFSample *sample, DWORD flags) override {
            if (id || flags || !sample) return E_INVALIDARG;
            if (!codec) return MF_E_TRANSFORM_TYPE_NOT_SET;
            if (drained || !packets.empty()) return MF_E_NOTACCEPTING;
            ComPtr<IMFMediaBuffer> buf;
            HRESULT hr = sample->ConvertToContiguousBuffer(&buf);
            if (FAILED(hr)) return hr;
            BYTE *data;
            DWORD length;
            if (FAILED(hr = buf->Lock(&data, nullptr, &length))) return hr;
            if (!sent && !filled) sample->GetSampleTime(&origin);
            hr = length % (channels * 2) ? E_INVALIDARG :
                feed(reinterpret_cast<int16_t *>(data), length / (channels * 2));
            buf->Unlock();
            return hr;
        }
        STDMETHODIMP ProcessOutput(DWORD flags, DWORD count, MFT_OUTPUT_DATA_BUFFER *out, DWORD *status) override {
            if (flags || count != 1 || !out || !status || out->dwStreamID) return E_INVALIDARG;
            *status = out->dwStatus = 0;
            out->pEvents = nullptr;
            if (packets.empty()) return MF_E_TRANSFORM_NEED_MORE_INPUT;
            ComPtr<IMFSample> sample(out->pSample);
            ComPtr<IMFMediaBuffer> buf;
            HRESULT hr;
            if (!sample && FAILED(hr = MFCreateSample(&sample))) return hr;
            if (FAILED(sample->GetBufferByIndex(0, &buf))) {
                if (FAILED(hr = MFCreateMemoryBuffer(max_packet, &buf)) ||
                    FAILED(hr = sample->AddBuffer(buf.Get()))) return hr;
            }
            BYTE *data;
            DWORD capacity;
            if (FAILED(hr = buf->Lock(&data, &capacity, nullptr))) return hr;
            auto &bytes = packets.front();
            if (capacity >= bytes.size()) std::memcpy(data, bytes.data(), bytes.size());
            buf->Unlock();
            if (capacity < bytes.size()) return MF_E_BUFFERTOOSMALL;
            if (FAILED(hr = buf->SetCurrentLength(static_cast<DWORD>(bytes.size())))) return hr;
            const auto time = received * 10000000 / rate;
            received += block;
            sample->SetSampleTime(origin + time);
            sample->SetSampleDuration(received * 10000000 / rate - time);
            sample->SetUINT32(MFSampleExtension_CleanPoint, TRUE);
            if (!out->pSample) out->pSample = sample.Detach();
            packets.pop_front();
            if (!packets.empty()) out->dwStatus = MFT_OUTPUT_DATA_BUFFER_INCOMPLETE;
            return S_OK;
        }
    };

    class Factory final : public IClassFactory {
    public:
        STDMETHODIMP QueryInterface(REFIID id, void **out) override {
            if (!out) return E_POINTER;
            *out = nullptr;
            if (id != IID_IUnknown && id != IID_IClassFactory) return E_NOINTERFACE;
            *out = static_cast<IClassFactory *>(this);
            AddRef();
            return S_OK;
        }
        ULONG STDMETHODCALLTYPE AddRef() override { return 2; }
        ULONG STDMETHODCALLTYPE Release() override { return 1; }
        STDMETHODIMP LockServer(BOOL) override { return S_OK; }
        STDMETHODIMP CreateInstance(IUnknown *outer, REFIID id, void **out) override {
            if (outer) return CLASS_E_NOAGGREGATION;
            auto *transform = new (std::nothrow) Audio;
            if (!transform) return E_OUTOFMEMORY;
            auto hr = transform->QueryInterface(id, out);
            transform->Release();
            return hr;
        }
    };
}

extern "C" __declspec(dllexport) HRESULT WINAPI SpiceRegisterAAC() {
    static Factory factory;
    MFT_REGISTER_TYPE_INFO in {MFMediaType_Audio, MFAudioFormat_PCM};
    MFT_REGISTER_TYPE_INFO out {MFMediaType_Audio, MFAudioFormat_AAC};
    av_log_set_level(AV_LOG_ERROR);
    return MFTRegisterLocal(&factory, MFT_CATEGORY_AUDIO_ENCODER, L"spice2x AAC-LC",
        MFT_ENUM_FLAG_SYNCMFT, 1, &in, 1, &out);
}
