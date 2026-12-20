// Standalone Wine adapter for IIDX WMAv2 keysounds.
// Decodes seekable single-stream ASF/WMAv2 in memory via static FFmpeg into a
// standard WAV IMFByteStream so Media Foundation reads it without late starts
// or truncated tails.
#define _WIN32_WINNT 0x0602
#include <windows.h>
#include <mfobjects.h>
#include <shlwapi.h>
#include <algorithm>
#include <cstring>
#include <vector>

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
        GetProcAddress(GetModuleHandleW(L"mfplat.dll"), "MFCreateMFByteStreamOnStream"));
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
