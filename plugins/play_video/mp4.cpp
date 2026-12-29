// Wine's MP4 media type handler can return E_NOTIMPL on the game's
// SetCurrentMediaType call. Mux the two compressed streams directly into
// the seekable byte stream owned by Play Video. No desktop or file capture.
#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mferror.h>
#include <wrl/client.h>
#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <new>
extern "C" {
#include <libavformat/avformat.h>
#include <libavcodec/avcodec.h>
}

namespace {
    using Microsoft::WRL::ComPtr;
    constexpr AVRational ticks {1, 10000000};
    constexpr unsigned max_sample = 32 * 1024 * 1024;

    class Mux {
        ComPtr<IMFByteStream> file;
        AVFormatContext *fmt = nullptr;
        AVIOContext *io = nullptr;
        AVStream *tracks[2] {};
        int64_t next[2] {};
        int64_t last[2] {-1, -1};
        int64_t duration[2] {};
        unsigned count[2] {};
        bool finished = false;
        bool header_written = false;
        bool submitted = false;
        bool failed = false;

        static int write(void *opaque, const uint8_t *p, int n) {
            ULONG written = 0;
            auto &sink = *static_cast<Mux *>(opaque);
            if (FAILED(sink.file->Write(p, n, &written)) || written != static_cast<ULONG>(n))
                return AVERROR(EIO);
            return n;
        }
        static int64_t seek(void *opaque, int64_t offset, int mode) {
            auto &sink = *static_cast<Mux *>(opaque);
            QWORD pos = 0;
            mode &= ~AVSEEK_FORCE;
            if (mode == AVSEEK_SIZE)
                return SUCCEEDED(sink.file->GetLength(&pos)) ? static_cast<int64_t>(pos) : AVERROR(EIO);
            if (mode == SEEK_CUR) {
                if (FAILED(sink.file->GetCurrentPosition(&pos))) return AVERROR(EIO);
            } else if (mode == SEEK_END) {
                if (FAILED(sink.file->GetLength(&pos))) return AVERROR(EIO);
            } else if (mode != SEEK_SET) return AVERROR(EINVAL);
            if (pos > INT64_MAX || offset < -static_cast<int64_t>(pos) ||
                    offset > INT64_MAX - static_cast<int64_t>(pos)) return AVERROR(EINVAL);
            pos += offset;
            return SUCCEEDED(sink.file->SetCurrentPosition(pos)) ? static_cast<int64_t>(pos) : AVERROR(EIO);
        }
        static bool extra(AVCodecParameters *p, const BYTE *data, size_t size) {
            if (!size || size > 65536) return false;
            p->extradata = static_cast<BYTE *>(av_mallocz(size + AV_INPUT_BUFFER_PADDING_SIZE));
            if (!p->extradata) return false;
            std::memcpy(p->extradata, data, size);
            p->extradata_size = static_cast<int>(size);
            return true;
        }

    public:
        Mux() = default;
        Mux(const Mux &) = delete;
        Mux &operator=(const Mux &) = delete;
        ~Mux() {
            if (io) av_freep(&io->buffer);
            avio_context_free(&io);
            avformat_free_context(fmt);
        }
        bool start(IMFByteStream *dest, IMFMediaType *video, IMFMediaType *audio) {
            file = dest;
            if (avformat_alloc_output_context2(&fmt, nullptr, "mp4", nullptr) < 0 || !fmt) return false;
            auto *buffer = static_cast<BYTE *>(av_malloc(65536));
            if (!buffer) return false;
            io = avio_alloc_context(buffer, 65536, 1, this, nullptr, write, seek);
            if (!io) { av_free(buffer); return false; }
            fmt->pb = io;
            fmt->flags |= AVFMT_FLAG_CUSTOM_IO;
            fmt->max_interleave_delta = 1000000;
            if (video) {
                if (!(tracks[0] = avformat_new_stream(fmt, nullptr))) return false;
                auto *v = tracks[0]->codecpar;
                UINT32 w = 0, h = 0, num = 0, den = 0;
                MFGetAttributeSize(video, MF_MT_FRAME_SIZE, &w, &h);
                MFGetAttributeRatio(video, MF_MT_FRAME_RATE, &num, &den);
                if (!w || !h || w > 4096 || h > 4096) return false;
                if (!num || !den || num > 1000000 || den > 100000) { num = 60; den = 1; }
                v->codec_type = AVMEDIA_TYPE_VIDEO;
                v->codec_id = AV_CODEC_ID_H264;
                v->width = w;
                v->height = h;
                v->format = AV_PIX_FMT_YUV420P;
                tracks[0]->time_base = {1, 90000};
                tracks[0]->avg_frame_rate = {static_cast<int>(num), static_cast<int>(den)};
                duration[0] = 10000000LL * den / num;
                BYTE *header = nullptr;
                UINT32 size = 0;
                if (SUCCEEDED(video->GetAllocatedBlob(MF_MT_MPEG_SEQUENCE_HEADER, &header, &size))) {
                    bool ok = extra(v, header, size);
                    CoTaskMemFree(header);
                    if (!ok) return false;
                }
            }

            if (audio) {
                if (!(tracks[1] = avformat_new_stream(fmt, nullptr))) return false;
                auto *a = tracks[1]->codecpar;
                auto hz = MFGetAttributeUINT32(audio, MF_MT_AUDIO_SAMPLES_PER_SECOND, 44100);
                auto channels = MFGetAttributeUINT32(audio, MF_MT_AUDIO_NUM_CHANNELS, 2);
                if ((hz != 44100 && hz != 48000) || (channels != 1 && channels != 2)) return false;
                tracks[1]->time_base = {1, static_cast<int>(hz)};
                duration[1] = 10240000000LL / hz;
                a->codec_type = AVMEDIA_TYPE_AUDIO;
                a->codec_id = AV_CODEC_ID_AAC;
                a->sample_rate = hz;
                av_channel_layout_default(&a->ch_layout, channels);
                a->frame_size = 1024;
                const int config = (2 << 11) | ((hz == 44100 ? 4 : 3) << 7) | (channels << 3);
                BYTE asc[] = {static_cast<BYTE>(config >> 8), static_cast<BYTE>(config)};
                if (!extra(a, asc, sizeof(asc))) return false;
            }
            // IIDX also opens optional streams that may never receive data.
            // Don't write an empty MP4 header into the game's output.
            return true;
        }

        HRESULT submit(unsigned index, IMFSample *sample) {
            if (finished) return MF_E_SHUTDOWN;
            if (!sample) return E_POINTER;
            submitted = true;
            if (!header_written) {
                if (avformat_write_header(fmt, nullptr) < 0) return E_FAIL;
                header_written = true;
            }
            ComPtr<IMFMediaBuffer> buffer;
            HRESULT hr = sample->ConvertToContiguousBuffer(&buffer);
            if (FAILED(hr)) return hr;
            BYTE *data;
            DWORD size;
            if (FAILED(hr = buffer->Lock(&data, nullptr, &size))) return hr;
            AVPacket *pkt = av_packet_alloc();
            if (!pkt || size > max_sample || !size || av_new_packet(pkt, size) < 0) {
                av_packet_free(&pkt);
                buffer->Unlock();
                return E_FAIL;
            }
            std::memcpy(pkt->data, data, size);
            buffer->Unlock();
            auto *stream = tracks[index];
            LONGLONG pts = 0, len = 0;
            if (FAILED(sample->GetSampleTime(&pts)) || pts < next[index] - duration[index] / 2 ||
                    pts > next[index] + 10LL * ticks.den)
                pts = next[index];
            // The final video sample can carry an unsigned millisecond
            // sentinel (0xfffffffd). It overflows the MP4 sample duration.
            if (FAILED(sample->GetSampleDuration(&len)) || len <= 0 || len > ticks.den)
                len = duration[index];
            next[index] = pts + len;
            pkt->stream_index = stream->index;
            pkt->pts = pkt->dts = std::max(last[index] + 1, av_rescale_q(pts, ticks, stream->time_base));
            last[index] = pkt->pts;
            pkt->duration = av_rescale_q(len, ticks, stream->time_base);
            if (index || !count[index] || MFGetAttributeUINT32(sample, MFSampleExtension_CleanPoint, FALSE))
                pkt->flags |= AV_PKT_FLAG_KEY;
            int result = av_interleaved_write_frame(fmt, pkt);
            av_packet_free(&pkt);
            if (result < 0 || io->error) return E_FAIL;
            ++count[index];
            return S_OK;
        }
        void note_failure() { failed = true; }
        HRESULT finish() {
            if (finished) return MF_E_SHUTDOWN;
            finished = true;
            if (!submitted) {
                std::fprintf(stderr, "Play Video: unused %s stream, no samples received\n",
                             tracks[0] ? "video" : "audio");
                return S_FALSE;
            }
            if (!header_written) return E_FAIL;
            int result = av_write_trailer(fmt);
            avio_flush(io);
            // Wine's file byte stream may implement Write and Seek but not Flush.
            const auto flush = file->Flush();
            bool ok = !failed && result >= 0 && !io->error && (SUCCEEDED(flush) || flush == E_NOTIMPL)
                   && (!tracks[0] || count[0]) && (!tracks[1] || count[1]);
            if (!ok) std::fprintf(stderr, "Play Video: trailer=%d, io=%d, flush=%08lx\n",
                                  result, io->error, flush);
            std::fprintf(stderr, "Play Video: MP4 %s, %u video frames, %u AAC packets, %lld bytes\n",
                         ok ? "finalized" : "failed", count[0], count[1], static_cast<long long>(io->bytes_written));
            return ok ? S_OK : E_FAIL;
        }
    };

    // Both streams share their containing sink's COM lifetime. No cycle
    // between the sink and its children, including early initialization errors.
    class Sink final : public IMFFinalizableMediaSink {
        std::atomic<ULONG> refs {1};
        std::mutex guard;
        bool closed = false;
        bool started = false;
        DWORD first = 0, stream_count = 0;
        ComPtr<IMFPresentationClock> clock;
        Mux mux;

        struct Stream final : IMFStreamSink {
            Sink *owner;
            DWORD id;
            ComPtr<IMFMediaTypeHandler> type;
            ComPtr<IMFMediaEventQueue> events;
            Stream(Sink *s, DWORD i) : owner(s), id(i) {}
            bool init(IMFMediaType *t) {
                return SUCCEEDED(MFCreateSimpleTypeHandler(&type)) &&
                       SUCCEEDED(type->SetCurrentMediaType(t)) && SUCCEEDED(MFCreateEventQueue(&events));
            }
            STDMETHODIMP QueryInterface(REFIID iid, void **out) override {
                if (!out) return E_POINTER;
                *out = nullptr;
                if (iid != IID_IUnknown && iid != IID_IMFStreamSink && iid != IID_IMFMediaEventGenerator)
                    return E_NOINTERFACE;
                *out = static_cast<IMFStreamSink *>(this);
                AddRef();
                return S_OK;
            }
            ULONG STDMETHODCALLTYPE AddRef() override { return owner->AddRef(); }
            ULONG STDMETHODCALLTYPE Release() override { return owner->Release(); }
            STDMETHODIMP GetMediaSink(IMFMediaSink **out) override {
                return owner->QueryInterface(IID_PPV_ARGS(out));
            }
            STDMETHODIMP GetIdentifier(DWORD *out) override {
                if (!out) return E_POINTER;
                *out = id;
                return S_OK;
            }
            STDMETHODIMP GetMediaTypeHandler(IMFMediaTypeHandler **out) override { return type.CopyTo(out); }
            STDMETHODIMP GetEvent(DWORD flags, IMFMediaEvent **event) override { return events->GetEvent(flags, event); }
            STDMETHODIMP BeginGetEvent(IMFAsyncCallback *cb, IUnknown *state) override {
                return events->BeginGetEvent(cb, state);
            }
            STDMETHODIMP EndGetEvent(IMFAsyncResult *r, IMFMediaEvent **e) override { return events->EndGetEvent(r, e); }
            STDMETHODIMP QueueEvent(MediaEventType t, REFGUID g, HRESULT hr, const PROPVARIANT *v) override {
                return events->QueueEventParamVar(t, g, hr, v);
            }
            STDMETHODIMP PlaceMarker(MFSTREAMSINK_MARKER_TYPE, const PROPVARIANT *, const PROPVARIANT *ctx) override {
                return QueueEvent(MEStreamSinkMarker, GUID_NULL, S_OK, ctx);
            }
            STDMETHODIMP ProcessSample(IMFSample *s) override {
                std::lock_guard lock(owner->guard);
                if (owner->closed) return MF_E_SHUTDOWN;
                if (!owner->started) return MF_E_INVALIDMEDIATYPE;
                const auto hr = owner->mux.submit(id, s);
                if (FAILED(hr)) owner->mux.note_failure();
                return hr;
            }
            STDMETHODIMP Flush() override { return S_OK; }
        };
        Stream streams[2] {{this, 0}, {this, 1}};
        ~Sink() = default;
    public:
        bool init(IMFByteStream *dest, IMFMediaType *v, IMFMediaType *a) {
            // The game can request audio alone. MF numbers present streams
            // contiguously, so the first stream is then audio at index zero.
            first = v ? 0 : 1;
            stream_count = unsigned(v != nullptr) + unsigned(a != nullptr);
            if ((v && !streams[0].init(v)) || (a && !streams[1].init(a))) return false;
            // IIDX dereferences the sink even after a failed factory call.
            // Keep a valid COM object on format errors and fail the recording
            // via ProcessSample and EndFinalize instead.
            started = mux.start(dest, v, a);
            std::fprintf(stderr, "Play Video: MP4 setup %s, video=%d audio=%d\n",
                         started ? "ready" : "failed", v != nullptr, a != nullptr);
            return true;
        }
        STDMETHODIMP QueryInterface(REFIID iid, void **out) override {
            if (!out) return E_POINTER;
            *out = nullptr;
            if (iid != IID_IUnknown && iid != IID_IMFMediaSink && iid != IID_IMFFinalizableMediaSink)
                return E_NOINTERFACE;
            *out = static_cast<IMFFinalizableMediaSink *>(this);
            AddRef();
            return S_OK;
        }
        ULONG STDMETHODCALLTYPE AddRef() override { return ++refs; }
        ULONG STDMETHODCALLTYPE Release() override {
            ULONG n = --refs;
            if (!n) delete this;
            return n;
        }
        STDMETHODIMP GetCharacteristics(DWORD *flags) override {
            if (!flags) return E_POINTER;
            *flags = MEDIASINK_FIXED_STREAMS | MEDIASINK_RATELESS;
            return S_OK;
        }
        STDMETHODIMP AddStreamSink(DWORD, IMFMediaType *, IMFStreamSink **) override { return MF_E_STREAMSINKS_FIXED; }
        STDMETHODIMP RemoveStreamSink(DWORD) override { return MF_E_STREAMSINKS_FIXED; }
        STDMETHODIMP GetStreamSinkCount(DWORD *n) override {
            if (!n) return E_POINTER;
            *n = stream_count;
            return S_OK;
        }
        STDMETHODIMP GetStreamSinkByIndex(DWORD i, IMFStreamSink **out) override {
            if (i >= stream_count) return MF_E_INVALIDINDEX;
            return streams[first + i].QueryInterface(IID_PPV_ARGS(out));
        }
        STDMETHODIMP GetStreamSinkById(DWORD id, IMFStreamSink **out) override {
            return id < first || id - first >= stream_count ? MF_E_INVALIDSTREAMNUMBER : GetStreamSinkByIndex(id - first, out);
        }
        STDMETHODIMP SetPresentationClock(IMFPresentationClock *c) override {
            std::lock_guard lock(guard);
            if (closed) return MF_E_SHUTDOWN;
            clock = c;
            return S_OK;
        }
        STDMETHODIMP GetPresentationClock(IMFPresentationClock **out) override {
            if (!out) return E_POINTER;
            std::lock_guard lock(guard);
            *out = nullptr;
            return clock ? clock.CopyTo(out) : MF_E_NO_CLOCK;
        }
        STDMETHODIMP Shutdown() override {
            std::lock_guard lock(guard);
            if (closed) return MF_E_SHUTDOWN;
            closed = true;
            for (auto &s : streams) if (s.events) s.events->Shutdown();
            clock.Reset();
            return S_OK;
        }
        STDMETHODIMP BeginFinalize(IMFAsyncCallback *cb, IUnknown *state) override {
            if (!cb) return E_POINTER;
            ComPtr<IMFAsyncResult> r;
            HRESULT hr = MFCreateAsyncResult(nullptr, cb, state, &r);
            if (FAILED(hr)) return hr;
            {
                std::lock_guard lock(guard);
                r->SetStatus(closed ? MF_E_SHUTDOWN : started ? mux.finish() : MF_E_INVALIDMEDIATYPE);
            }
            return MFInvokeCallback(r.Get());
        }
        STDMETHODIMP EndFinalize(IMFAsyncResult *r) override { return r ? r->GetStatus() : E_POINTER; }
    };
}

extern "C" __declspec(dllexport) HRESULT WINAPI SpiceCreateMP4(
        IMFByteStream *dest, IMFMediaType *video, IMFMediaType *audio, IMFMediaSink **out) {
    if (!out) return E_POINTER;
    *out = nullptr;
    if (!dest || (!video && !audio)) return E_INVALIDARG;
    auto *sink = new (std::nothrow) Sink;
    if (!sink) return E_OUTOFMEMORY;
    if (!sink->init(dest, video, audio)) {
        sink->Release();
        return E_FAIL;
    }
    *out = sink;
    return S_OK;
}
