// Standalone Wine adapter for IIDX WMAv2 keysounds.
// Decodes seekable single-stream ASF/WMAv2 in memory via static FFmpeg, without
// late starts or truncated tails, and hands the game the PCM through a source
// reader of its own. Setting up Wine's reader takes longer than decoding does,
// so that one only gets a WAV of the sound if the game asks for anything unusual.
//
// Works standalone with unmodified spice64.exe via `-k SpiceWMA.dll`: on attach
// under Wine, patches bm2dx.dll's MFCreateSourceReaderFromByteStream IAT entry.
#define _WIN32_WINNT 0x0602
#include <windows.h>
#include <initguid.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mfreadwrite.h>
#include <mferror.h>
#include <shlwapi.h>
#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstring>
#include <new>
#include <utility>
#include <vector>

extern "C" {
#include <libavformat/avformat.h>
#include <libavcodec/avcodec.h>
#include <libavutil/log.h>
#include <libswresample/swresample.h>
}

// Missing from the headers of some mingw versions.
STDAPI MFCreateMFByteStreamOnStream(IStream *, IMFByteStream **);

namespace {
    constexpr size_t max_input = 16 * 1024 * 1024;
    constexpr size_t max_output = 64 * 1024 * 1024;
    constexpr unsigned header_size = 44;
    constexpr BYTE asf_header[] = {
        0x30, 0x26, 0xb2, 0x75, 0x8e, 0x66, 0xcf, 0x11,
        0xa6, 0xd9, 0x00, 0xaa, 0x00, 0x62, 0xce, 0x6c
    };

    struct Decoder {
        const BYTE *data;
        size_t remaining;
        AVFormatContext *format = avformat_alloc_context();
        AVIOContext *io = nullptr;
        AVCodecContext *codec = nullptr;
        AVPacket *packet = av_packet_alloc();
        AVFrame *frame = av_frame_alloc();
        SwrContext *swr = nullptr;
        std::vector<BYTE> wave;

        explicit Decoder(const std::vector<BYTE> &bytes)
            : data(bytes.data()), remaining(bytes.size()) {}
        Decoder(const Decoder &) = delete;
        Decoder &operator=(const Decoder &) = delete;

        ~Decoder() {
            swr_free(&swr);
            av_frame_free(&frame);
            av_packet_free(&packet);
            avcodec_free_context(&codec);
            avformat_close_input(&format);
            if (io) {
                av_freep(&io->buffer);
            }
            avio_context_free(&io);
        }

        static int read(void *opaque, uint8_t *dst, int size) {
            auto &self = *static_cast<Decoder *>(opaque);
            if (!self.remaining) {
                return AVERROR_EOF;
            }
            const size_t n = std::min<size_t>(size, self.remaining);
            std::memcpy(dst, self.data, n);
            self.data += n;
            self.remaining -= n;
            return static_cast<int>(n);
        }

        bool append(const AVPacket *input) {
            if (avcodec_send_packet(codec, input) < 0) {
                return false;
            }
            for (;;) {
                const int status = avcodec_receive_frame(codec, frame);
                if (status == AVERROR(EAGAIN) || status == AVERROR_EOF) {
                    return true;
                }
                if (status < 0 || frame->sample_rate != codec->sample_rate ||
                        frame->ch_layout.nb_channels != codec->ch_layout.nb_channels ||
                        frame->format != codec->sample_fmt || frame->nb_samples <= 0) {
                    return false;
                }
                const size_t size = wave.size();
                const size_t bytes = static_cast<size_t>(frame->nb_samples) * codec->ch_layout.nb_channels * 2;
                if (bytes > max_output - size) {
                    return false;
                }
                wave.resize(size + bytes);
                BYTE *dst = wave.data() + size;
                if (swr_convert(swr, &dst, frame->nb_samples, frame->extended_data,
                        frame->nb_samples) != frame->nb_samples) {
                    return false;
                }
                av_frame_unref(frame);
            }
        }

        template<typename T>
        void put(size_t offset, T value) {
            std::memcpy(wave.data() + offset, &value, sizeof(value));
        }

        HRESULT decode() {
            static const bool quiet = (av_log_set_level(AV_LOG_QUIET), true);
            (void)quiet;
            if (!format || !packet || !frame) {
                return E_OUTOFMEMORY;
            }
            const AVInputFormat *asf = av_find_input_format("asf");
            if (!asf) {
                return E_FAIL;
            }
            auto *buffer = static_cast<BYTE *>(av_malloc(16384));
            if (!buffer) {
                return E_OUTOFMEMORY;
            }
            io = avio_alloc_context(buffer, 16384, 0, this, read, nullptr, nullptr);
            if (!io) {
                av_free(buffer);
                return E_OUTOFMEMORY;
            }
            format->pb = io;
            format->flags |= AVFMT_FLAG_CUSTOM_IO;
            if (avformat_open_input(&format, nullptr, asf, nullptr) < 0) {
                return E_FAIL;
            }
            if (format->nb_streams != 1) {
                return S_FALSE;
            }
            const auto *params = format->streams[0]->codecpar;
            if (params->codec_id != AV_CODEC_ID_WMAV2) {
                return S_FALSE;
            }
            const auto *decoder = avcodec_find_decoder(params->codec_id);
            if (!decoder) {
                return E_FAIL;
            }
            codec = avcodec_alloc_context3(decoder);
            if (!codec || avcodec_parameters_to_context(codec, params) < 0 ||
                    avcodec_open2(codec, decoder, nullptr) < 0) {
                return E_FAIL;
            }
            const int channels = codec->ch_layout.nb_channels;
            const int rate = codec->sample_rate;
            if ((channels != 1 && channels != 2) || rate < 8000 || rate > 96000) {
                return S_FALSE;
            }
            if (swr_alloc_set_opts2(&swr, &codec->ch_layout, AV_SAMPLE_FMT_S16, rate,
                    &codec->ch_layout, codec->sample_fmt, rate, 0, nullptr) < 0 ||
                    swr_init(swr) < 0) {
                return E_FAIL;
            }

            wave.resize(header_size);
            int status = 0;
            while ((status = av_read_frame(format, packet)) >= 0) {
                if (packet->stream_index != 0 || !append(packet)) {
                    return E_FAIL;
                }
                av_packet_unref(packet);
            }
            if (status != AVERROR_EOF || !append(nullptr) || wave.size() == header_size) {
                return E_FAIL;
            }
            std::memcpy(wave.data(), "RIFF", 4);
            put<uint32_t>(4, static_cast<uint32_t>(wave.size() - 8));
            std::memcpy(wave.data() + 8, "WAVEfmt ", 8);
            put<uint32_t>(16, 16);
            put<uint16_t>(20, WAVE_FORMAT_PCM);
            put<uint16_t>(22, static_cast<uint16_t>(channels));
            put<uint32_t>(24, static_cast<uint32_t>(rate));
            put<uint32_t>(28, static_cast<uint32_t>(rate * channels * 2));
            put<uint16_t>(32, static_cast<uint16_t>(channels * 2));
            put<uint16_t>(34, 16);
            std::memcpy(wave.data() + 36, "data", 4);
            put<uint32_t>(40, static_cast<uint32_t>(wave.size() - header_size));
            return S_OK;
        }
    };
}

namespace {
    using CreateSourceReaderFn = HRESULT (WINAPI *)(IMFByteStream *, IMFAttributes *, IMFSourceReader **);
    CreateSourceReaderFn create_reader_orig = nullptr;
    std::atomic<bool> logged_first { false };
    std::atomic<bool> logged_fail { false };

    // S_FALSE means that it isn't a keysound, and that Wine should open it.
    HRESULT decode_keysound(IMFByteStream *src, std::vector<BYTE> &wave) noexcept {
        DWORD caps = 0;
        QWORD size = 0;
        QWORD position = 0;
        if (!src || FAILED(src->GetCapabilities(&caps)) || !(caps & MFBYTESTREAM_IS_SEEKABLE) ||
                FAILED(src->GetCurrentPosition(&position)) || position != 0 ||
                FAILED(src->GetLength(&size)) || size < sizeof(asf_header) || size > max_input) {
            return S_FALSE;
        }
        try {
            BYTE magic[sizeof(asf_header)];
            ULONG got = 0;
            HRESULT hr = src->Read(magic, sizeof(magic), &got);
            if (FAILED(src->SetCurrentPosition(0))) {
                return E_FAIL;
            }
            if (FAILED(hr) || got != sizeof(magic) || std::memcmp(magic, asf_header, sizeof(magic)) != 0) {
                return S_FALSE;
            }
            std::vector<BYTE> bytes(static_cast<size_t>(size));
            hr = src->Read(bytes.data(), static_cast<ULONG>(size), &got);
            if (FAILED(src->SetCurrentPosition(0)) || FAILED(hr) || got != size) {
                return E_FAIL;
            }
            Decoder voice(bytes);
            hr = voice.decode();
            if (hr == S_OK) {
                wave = std::move(voice.wave);
            }
            return hr;
        } catch (...) {
            return E_OUTOFMEMORY;
        }
    }

    // Has Wine read a decoded keysound.
    HRESULT open_wave(const std::vector<BYTE> &wave, IMFAttributes *attributes, IMFSourceReader **reader) {
        IStream *stream = SHCreateMemStream(wave.data(), static_cast<UINT>(wave.size()));
        if (!stream) {
            return E_OUTOFMEMORY;
        }
        IMFByteStream *bytes = nullptr;
        HRESULT hr = MFCreateMFByteStreamOnStream(stream, &bytes);
        stream->Release();
        if (SUCCEEDED(hr)) {
            hr = create_reader_orig(bytes, attributes, reader);
            bytes->Release();
        }
        return hr;
    }

    // Gives the game a decoded keysound as a single sample.
    class PcmReader final : public IMFSourceReader {
        std::atomic<ULONG> refs { 1 };
        const std::vector<BYTE> wave;
        SRWLOCK lock = SRWLOCK_INIT;
        IMFMediaType *type = nullptr;
        IMFSourceReader *wine = nullptr;
        bool done = false;

        struct Locked {
            SRWLOCK &lock;
            explicit Locked(SRWLOCK &l) : lock(l) { AcquireSRWLockExclusive(&lock); }
            ~Locked() { ReleaseSRWLockExclusive(&lock); }
            Locked(const Locked &) = delete;
            Locked &operator=(const Locked &) = delete;
        };

        ~PcmReader() {
            if (type) {
                type->Release();
            }
            if (wine) {
                wine->Release();
            }
        }

        template<typename T>
        T field(size_t offset) const {
            T value;
            std::memcpy(&value, wave.data() + offset, sizeof(value));
            return value;
        }

        DWORD channels() const { return field<uint16_t>(22); }
        DWORD rate() const { return field<uint32_t>(24); }

        static bool known(DWORD stream) {
            return stream == static_cast<DWORD>(MF_SOURCE_READER_FIRST_AUDIO_STREAM) || stream == 0;
        }

        // Anything the game's loader doesn't do goes to Wine's reader, opened on the same sound.
        HRESULT use_wine() {
            if (wine) {
                return S_OK;
            }
            IMFSourceReader *reader = nullptr;
            const HRESULT hr = open_wave(wave, nullptr, &reader);
            if (FAILED(hr)) {
                return hr;
            }
            // The game already has the whole sound, so don't let it read that again.
            for (DWORD flags = 0; done && !(flags & (MF_SOURCE_READERF_ENDOFSTREAM | MF_SOURCE_READERF_ERROR));) {
                IMFSample *sample = nullptr;
                const HRESULT read = reader->ReadSample(
                    static_cast<DWORD>(MF_SOURCE_READER_FIRST_AUDIO_STREAM), 0, nullptr, &flags, nullptr, &sample);
                if (sample) {
                    sample->Release();
                }
                if (FAILED(read)) {
                    reader->Release();
                    return read;
                }
            }
            wine = reader;
            return S_OK;
        }

        // Whether the wanted type describes the sound as it is, however much of it is filled in.
        bool matches(IMFMediaType *wanted) const {
            GUID guid;
            if (FAILED(wanted->GetGUID(MF_MT_MAJOR_TYPE, &guid)) || guid != MFMediaType_Audio ||
                    FAILED(wanted->GetGUID(MF_MT_SUBTYPE, &guid)) || guid != MFAudioFormat_PCM) {
                return false;
            }
            const auto same = [this, wanted](REFGUID key, bool required) {
                UINT32 value = 0;
                UINT32 ours = 0;
                if (FAILED(wanted->GetUINT32(key, &value))) {
                    return !required;
                }
                return SUCCEEDED(type->GetUINT32(key, &ours)) && value == ours;
            };
            return same(MF_MT_AUDIO_BITS_PER_SAMPLE, true) && same(MF_MT_AUDIO_NUM_CHANNELS, true) &&
                same(MF_MT_AUDIO_SAMPLES_PER_SECOND, true) && same(MF_MT_AUDIO_BLOCK_ALIGNMENT, false) &&
                same(MF_MT_AUDIO_AVG_BYTES_PER_SECOND, false) && same(MF_MT_AUDIO_VALID_BITS_PER_SAMPLE, false) &&
                same(MF_MT_AUDIO_CHANNEL_MASK, false);
        }

        HRESULT copy_type(IMFMediaType **out) const {
            HRESULT hr = MFCreateMediaType(out);
            if (SUCCEEDED(hr) && FAILED(hr = type->CopyAllItems(*out))) {
                (*out)->Release();
                *out = nullptr;
            }
            return hr;
        }

        HRESULT make_sample(IMFSample **out) const {
            const DWORD size = static_cast<DWORD>(wave.size() - header_size);
            IMFMediaBuffer *buffer = nullptr;
            HRESULT hr = MFCreateMemoryBuffer(size, &buffer);
            if (FAILED(hr)) {
                return hr;
            }
            BYTE *data = nullptr;
            if (SUCCEEDED(hr = buffer->Lock(&data, nullptr, nullptr))) {
                std::memcpy(data, wave.data() + header_size, size);
                buffer->Unlock();
                hr = buffer->SetCurrentLength(size);
            }
            IMFSample *sample = nullptr;
            if (SUCCEEDED(hr) && SUCCEEDED(hr = MFCreateSample(&sample))) {
                const LONGLONG frames = size / (2 * channels());
                if (SUCCEEDED(hr = sample->AddBuffer(buffer)) && SUCCEEDED(hr = sample->SetSampleTime(0)) &&
                        SUCCEEDED(hr = sample->SetSampleDuration(frames * 10000000 / rate()))) {
                    *out = sample;
                } else {
                    sample->Release();
                }
            }
            buffer->Release();
            return hr;
        }

    public:
        explicit PcmReader(std::vector<BYTE> &&bytes) : wave(std::move(bytes)) {}

        HRESULT initialize() {
            WAVEFORMATEXTENSIBLE format {};
            auto &w = format.Format;
            w.wFormatTag = WAVE_FORMAT_EXTENSIBLE;
            w.nChannels = static_cast<WORD>(channels());
            w.nSamplesPerSec = rate();
            w.wBitsPerSample = 16;
            w.nBlockAlign = static_cast<WORD>(w.nChannels * 2);
            w.nAvgBytesPerSec = w.nSamplesPerSec * w.nBlockAlign;
            w.cbSize = sizeof(format) - sizeof(w);
            format.Samples.wValidBitsPerSample = 16;
            // The game counts the speakers in here to get the number of channels.
            format.dwChannelMask = w.nChannels == 1 ? SPEAKER_FRONT_CENTER : SPEAKER_FRONT_LEFT | SPEAKER_FRONT_RIGHT;
            format.SubFormat = MFAudioFormat_PCM;
            const HRESULT hr = MFCreateMediaType(&type);
            return FAILED(hr) ? hr : MFInitMediaTypeFromWaveFormatEx(type, &w, sizeof(format));
        }

        STDMETHODIMP QueryInterface(REFIID id, void **out) override {
            if (!out) {
                return E_POINTER;
            }
            *out = nullptr;
            if (id != IID_IUnknown && id != IID_IMFSourceReader) {
                return E_NOINTERFACE;
            }
            *out = static_cast<IMFSourceReader *>(this);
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

        STDMETHODIMP GetStreamSelection(DWORD stream, BOOL *selected) override {
            const Locked guard(lock);
            const HRESULT hr = use_wine();
            return FAILED(hr) ? hr : wine->GetStreamSelection(stream, selected);
        }

        STDMETHODIMP SetStreamSelection(DWORD stream, BOOL selected) override {
            const Locked guard(lock);
            // Selecting the only stream changes nothing.
            if (!wine && selected && (known(stream) || stream == static_cast<DWORD>(MF_SOURCE_READER_ALL_STREAMS))) {
                return S_OK;
            }
            const HRESULT hr = use_wine();
            return FAILED(hr) ? hr : wine->SetStreamSelection(stream, selected);
        }

        STDMETHODIMP GetNativeMediaType(DWORD stream, DWORD index, IMFMediaType **out) override {
            const Locked guard(lock);
            const HRESULT hr = use_wine();
            return FAILED(hr) ? hr : wine->GetNativeMediaType(stream, index, out);
        }

        STDMETHODIMP GetCurrentMediaType(DWORD stream, IMFMediaType **out) override {
            const Locked guard(lock);
            if (!wine && known(stream) && out) {
                return copy_type(out);
            }
            const HRESULT hr = use_wine();
            return FAILED(hr) ? hr : wine->GetCurrentMediaType(stream, out);
        }

        STDMETHODIMP SetCurrentMediaType(DWORD stream, DWORD *reserved, IMFMediaType *wanted) override {
            const Locked guard(lock);
            if (!wine && !reserved && known(stream) && wanted && matches(wanted)) {
                return S_OK;
            }
            const HRESULT hr = use_wine();
            return FAILED(hr) ? hr : wine->SetCurrentMediaType(stream, reserved, wanted);
        }

        STDMETHODIMP SetCurrentPosition(REFGUID format, REFPROPVARIANT position) override {
            const Locked guard(lock);
            const HRESULT hr = use_wine();
            return FAILED(hr) ? hr : wine->SetCurrentPosition(format, position);
        }

        STDMETHODIMP ReadSample(DWORD stream, DWORD control, DWORD *actual, DWORD *flags,
                LONGLONG *time, IMFSample **sample) override {
            const Locked guard(lock);
            if (wine || control || !flags || !sample ||
                    !(known(stream) || stream == static_cast<DWORD>(MF_SOURCE_READER_ANY_STREAM))) {
                const HRESULT hr = use_wine();
                return FAILED(hr) ? hr : wine->ReadSample(stream, control, actual, flags, time, sample);
            }
            *flags = done ? MF_SOURCE_READERF_ENDOFSTREAM : 0;
            *sample = nullptr;
            if (actual) {
                *actual = 0;
            }
            if (time) {
                *time = 0;
            }
            if (done) {
                return S_OK;
            }
            const HRESULT hr = make_sample(sample);
            done = SUCCEEDED(hr);
            return hr;
        }

        STDMETHODIMP Flush(DWORD stream) override {
            const Locked guard(lock);
            return wine ? wine->Flush(stream) : S_OK;
        }

        STDMETHODIMP GetServiceForStream(DWORD stream, REFGUID service, REFIID id, void **out) override {
            const Locked guard(lock);
            const HRESULT hr = use_wine();
            return FAILED(hr) ? hr : wine->GetServiceForStream(stream, service, id, out);
        }

        STDMETHODIMP GetPresentationAttribute(DWORD stream, REFGUID attribute, PROPVARIANT *out) override {
            const Locked guard(lock);
            const HRESULT hr = use_wine();
            return FAILED(hr) ? hr : wine->GetPresentationAttribute(stream, attribute, out);
        }
    };

    HRESULT WINAPI hooked_create_source_reader(
            IMFByteStream *source, IMFAttributes *attributes, IMFSourceReader **reader) {
        std::vector<BYTE> wave;
        HRESULT hr = decode_keysound(source, wave);
        if (hr == S_OK) {
            if (attributes || !reader) {
                hr = open_wave(wave, attributes, reader);
            } else {
                auto *pcm = new (std::nothrow) PcmReader(std::move(wave));
                hr = pcm ? pcm->initialize() : E_OUTOFMEMORY;
                if (SUCCEEDED(hr)) {
                    *reader = pcm;
                } else if (pcm) {
                    pcm->Release();
                }
            }
            if (SUCCEEDED(hr)) {
                if (!logged_first.exchange(true)) {
                    std::fputs("SpiceWMA: decoding WMAv2 keysounds to PCM in memory\n", stderr);
                }
                return hr;
            }
        }
        if (FAILED(hr) && !logged_fail.exchange(true)) {
            std::fprintf(stderr, "SpiceWMA: conversion failed (0x%08lx), falling back to Wine\n",
                    static_cast<unsigned long>(hr));
        }
        return create_reader_orig(source, attributes, reader);
    }

    bool patch_bm2dx_iat() {
        const auto ntdll = GetModuleHandleW(L"ntdll.dll");
        if (!ntdll || !GetProcAddress(ntdll, "wine_get_version")) {
            return false;
        }
        HMODULE game = GetModuleHandleW(L"bm2dx.dll");
        if (!game) {
            return false;
        }
        auto *base = reinterpret_cast<unsigned char *>(game);
        const auto *dos = reinterpret_cast<const IMAGE_DOS_HEADER *>(base);
        if (dos->e_magic != IMAGE_DOS_SIGNATURE) {
            return false;
        }
        const auto *nt = reinterpret_cast<const IMAGE_NT_HEADERS64 *>(base + dos->e_lfanew);
        if (nt->Signature != IMAGE_NT_SIGNATURE ||
                nt->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR64_MAGIC) {
            return false;
        }
        const auto &dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
        if (!dir.VirtualAddress) {
            return false;
        }
        auto *desc = reinterpret_cast<const IMAGE_IMPORT_DESCRIPTOR *>(base + dir.VirtualAddress);
        for (; desc->Name; ++desc) {
            if (!desc->OriginalFirstThunk || !desc->FirstThunk) {
                continue;
            }
            auto *orig_thunk = reinterpret_cast<const IMAGE_THUNK_DATA64 *>(base + desc->OriginalFirstThunk);
            auto *iat_thunk = reinterpret_cast<IMAGE_THUNK_DATA64 *>(base + desc->FirstThunk);
            for (; orig_thunk->u1.AddressOfData; ++orig_thunk, ++iat_thunk) {
                if (IMAGE_SNAP_BY_ORDINAL64(orig_thunk->u1.Ordinal)) {
                    continue;
                }
                const auto *by_name = reinterpret_cast<const IMAGE_IMPORT_BY_NAME *>(
                    base + orig_thunk->u1.AddressOfData);
                if (std::strcmp(reinterpret_cast<const char *>(by_name->Name),
                        "MFCreateSourceReaderFromByteStream") != 0) {
                    continue;
                }
                DWORD old_protect = 0;
                if (!VirtualProtect(&iat_thunk->u1.Function, sizeof(ULONGLONG), PAGE_READWRITE, &old_protect)) {
                    return false;
                }
                create_reader_orig = reinterpret_cast<CreateSourceReaderFn>(iat_thunk->u1.Function);
                iat_thunk->u1.Function = reinterpret_cast<ULONGLONG>(hooked_create_source_reader);
                DWORD dummy = 0;
                VirtualProtect(&iat_thunk->u1.Function, sizeof(ULONGLONG), old_protect, &dummy);
                return true;
            }
        }
        return false;
    }
}

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        DisableThreadLibraryCalls(inst);
        patch_bm2dx_iat();
    }
    return TRUE;
}
