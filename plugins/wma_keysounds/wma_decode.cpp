// Standalone Wine adapter for IIDX WMAv2 keysounds.
// Decodes seekable single-stream ASF/WMAv2 in memory via static FFmpeg into a
// standard WAV IMFByteStream so Media Foundation reads it without late starts
// or truncated tails.
//
// Works standalone with unmodified spice64.exe via `-k SpiceWMA.dll`: on attach
// under Wine, patches bm2dx.dll's MFCreateSourceReaderFromByteStream IAT entry.
#define _WIN32_WINNT 0x0602
#include <windows.h>
#include <mfobjects.h>
#include <shlwapi.h>
#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstring>
#include <vector>

struct IMFSourceReader;

extern "C" {
#include <libavformat/avformat.h>
#include <libavcodec/avcodec.h>
#include <libavutil/log.h>
#include <libswresample/swresample.h>
}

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

extern "C" __declspec(dllexport) HRESULT WINAPI SpiceDecodeWma(
        IMFByteStream *src, IMFByteStream **out) noexcept {
    if (!src || !out) {
        return E_POINTER;
    }
    *out = nullptr;
    using WrapStream = HRESULT (WINAPI *)(IStream *, IMFByteStream **);
    static const auto wrap = reinterpret_cast<WrapStream>(
        reinterpret_cast<void *>(GetProcAddress(GetModuleHandleW(L"mfplat.dll"), "MFCreateMFByteStreamOnStream")));
    if (!wrap) {
        return E_NOTIMPL;
    }
    DWORD caps = 0;
    QWORD size = 0;
    QWORD position = 0;
    if (FAILED(src->GetCapabilities(&caps)) || !(caps & MFBYTESTREAM_IS_SEEKABLE) ||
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
        if (hr != S_OK) {
            return hr;
        }
        IStream *stream = SHCreateMemStream(voice.wave.data(), static_cast<UINT>(voice.wave.size()));
        if (!stream) {
            return E_OUTOFMEMORY;
        }
        hr = wrap(stream, out);
        stream->Release();
        return hr;
    } catch (...) {
        return E_OUTOFMEMORY;
    }
}

namespace {
    using CreateSourceReaderFn = HRESULT (WINAPI *)(IMFByteStream *, IMFAttributes *, IMFSourceReader **);
    CreateSourceReaderFn create_reader_orig = nullptr;
    std::atomic<bool> logged_first { false };
    std::atomic<bool> logged_fail { false };

    HRESULT WINAPI hooked_create_source_reader(
            IMFByteStream *source, IMFAttributes *attributes, IMFSourceReader **reader) {
        IMFByteStream *wave = nullptr;
        HRESULT conv = SpiceDecodeWma(source, &wave);
        if (conv == S_OK && wave) {
            conv = create_reader_orig(wave, attributes, reader);
            wave->Release();
            if (SUCCEEDED(conv)) {
                if (!logged_first.exchange(true)) {
                    std::fputs("SpiceWMA: decoding WMAv2 keysounds to PCM in memory\n", stderr);
                }
                return conv;
            }
        }
        if (FAILED(conv) && !logged_fail.exchange(true)) {
            std::fprintf(stderr, "SpiceWMA: conversion failed (0x%08lx), falling back to Wine\n",
                    static_cast<unsigned long>(conv));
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
