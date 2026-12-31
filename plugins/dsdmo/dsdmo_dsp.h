#pragma once

// DirectSound DMO DSP implementations for the IIDX and SDVX mixers when
// Wine's built-in dsdmo.dll returns E_NOTIMPL for in-place processing.
// Filter state persists across callbacks regardless of ASIO block size,
// and delay lines are allocated only during format negotiation.
#include <algorithm>
#include <array>
#include <cmath>
#include <type_traits>
#include <vector>

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <dsound.h>
#ifdef __SSE2__
#include <xmmintrin.h>
#endif

namespace spice_dsdmo {
    constexpr double pi = 3.141592653589793;
    constexpr unsigned max_channels = 8;

    // A NaN or infinity would stay in the filters and delay lines for good.
    inline float finite_or_zero(float x) { return std::isfinite(x) ? x : 0.f; }

    // Fading tails end in denormals, which take some CPUs a hundred times longer.
    // The 32-bit build computes on the x87, which has no such mode.
    struct FlushDenormals {
#ifdef __SSE2__
        const unsigned saved = _mm_getcsr();
        FlushDenormals() { _mm_setcsr(saved | 0x8040); }
        ~FlushDenormals() { _mm_setcsr(saved); }
#else
        FlushDenormals() {}
#endif
        FlushDenormals(const FlushDenormals &) = delete;
        FlushDenormals &operator=(const FlushDenormals &) = delete;
    };

    inline float amplitude(float db) {
        return std::pow(10.f, std::clamp(db, -100.f, 60.f) / 20.f);
    }

    // Both nonlinear effects interpolate linearly between powers of two.
    inline float octave_level(float x) {
        int power = 0;
        const float fraction = std::frexp(std::max(x, 1.f / 65536.f), &power);
        return static_cast<float>(power) + fraction * 2.f - 2.f;
    }

    struct Filter {
        double b0 = 1, b1 = 0, b2 = 0, a1 = 0, a2 = 0;
        double z1[max_channels] {}, z2[max_channels] {};

        float apply(float x, unsigned ch) {
            const double y = b0 * x + z1[ch];
            z1[ch] = b1 * x - a1 * y + z2[ch];
            z2[ch] = b2 * x - a2 * y;
            if (std::abs(z1[ch]) + std::abs(z2[ch]) < 1e-25) {
                z1[ch] = 0;
                z2[ch] = 0;
            }
            return static_cast<float>(y);
        }
    };

    struct Effect {
        unsigned rate = 44100;
        unsigned channels = 2;
        void reset() {}
    };

    struct Equalizer : Effect {
        static constexpr DSFXParamEq defaults { 8000, 12, 0 };

        // Keep band-pass state independent of output gain. This lattice matches
        // Windows 11 ParamEq impulse responses across center frequency jumps.
        struct State {
            double first = 0;
            double second = 0;
        };
        std::array<State, max_channels> state {};
        double cosine = 0, feed = 0, feedback = 0, gain = 0;

        void reset() { state = {}; }

        void set(const DSFXParamEq &p) {
            const double w = 2.0 * pi * std::clamp(static_cast<double>(p.fCenter) / rate, 0.0001, 1.0 / 3.0);
            const double a = std::pow(10.0, std::clamp(static_cast<double>(p.fGain), -24.0, 24.0) / 40.0);
            const double alpha = std::sin(w) * std::sinh(std::log(2.0) / 2.0 *
                std::clamp(static_cast<double>(p.fBandwidth) / 12.0, 0.01, 3.0) * w / std::sin(w));
            cosine = std::cos(w);
            feed = alpha / (a + alpha);
            feedback = 1.0 - 2.0 * feed;
            gain = a * a - 1.0;
        }

        void frame(float *x) {
            for (unsigned i = 0; i < channels; ++i) {
                auto &s = state[i];
                const double input = feed * x[i];
                const double band = input + s.first;
                const double delayed = input + feedback * band;
                s.first = cosine * delayed + s.second;
                s.second = cosine * s.first - delayed;
                if (std::abs(s.first) + std::abs(s.second) < 1e-25) {
                    s = {};
                }
                x[i] = static_cast<float>(x[i] + gain * band);
            }
        }
    };

    struct Gargle : Effect {
        static constexpr DSFXGargle defaults { 20, DSFXGARGLE_WAVE_TRIANGLE };
        unsigned phase = 0;
        unsigned period = 1;
        bool square = false;

        void reset() { phase = 0; }

        void set(const DSFXGargle &p) {
            period = std::max(1u, rate / static_cast<unsigned>(
                std::clamp(p.dwRateHz, static_cast<DWORD>(1), static_cast<DWORD>(1000))));
            square = p.dwWaveShape == DSFXGARGLE_WAVE_SQUARE;
        }

        void frame(float *x) {
            // Both endpoints of the integer ramp are present in the DMO.
            if (++phase > period) {
                phase = 0;
            }
            const unsigned level = square
                ? (phase <= period / 2 ? period / 2 : 0)
                : std::min(phase, period - phase);
            const float gain = 2.f * static_cast<float>(level) / static_cast<float>(period);
            for (unsigned i = 0; i < channels; ++i) {
                x[i] *= gain;
            }
        }
    };

    struct Compressor : Effect {
        static constexpr DSFXCompressor defaults { 0, 10, 200, -20, 3, 4 };
        // Matches Windows 11 DirectSound DMO at 44.1/48 kHz: float samples use
        // the same numerical levels as signed 16-bit PCM. Undo normalization
        // only for integer input.
        bool integer_input = false;
        float attack = 0, release = 0, threshold = 0, exponent = 0, makeup = 1;
        float envelope = -16;
        float history[2][max_channels] {};
        unsigned cursor = 0;

        void reset() {
            envelope = -16;
            cursor = 0;
            for (auto &row : history) {
                std::fill_n(row, max_channels, 0.f);
            }
        }

        static float linear(float value) {
            const float power = std::floor(value);
            return std::ldexp(1.f + (value - power), static_cast<int>(power));
        }

        void set(const DSFXCompressor &p) {
            attack = std::pow(10.f, -1000.f / (rate * std::clamp(p.fAttack, 0.01f, 500.f)));
            release = std::pow(10.f, -1000.f / (rate * std::clamp(p.fRelease, 50.f, 3000.f)));
            threshold = 16.f + std::clamp(p.fThreshold, -60.f, 0.f) / 6.0206f;
            exponent = 1.f / std::clamp(p.fRatio, 1.f, 100.f) - 1.f;
            makeup = amplitude(p.fGain);
        }

        void frame(float *x) {
            float sum = 0;
            for (unsigned i = 0; i < channels; ++i) {
                sum += std::abs(x[i]);
            }
            const float input = octave_level(sum / static_cast<float>(channels) * (integer_input ? 32768.f : 1.f));
            const float coeff = input > envelope ? attack : release;
            envelope = input + coeff * (envelope - input);
            float gain = makeup;
            if (envelope > threshold) {
                gain *= linear((envelope - threshold) * exponent);
            }
            // Two-frame local predelay matching the system DMO across 0-4 ms.
            for (unsigned i = 0; i < channels; ++i) {
                const float dry = x[i];
                x[i] = history[cursor][i] * gain;
                history[cursor][i] = dry;
            }
            cursor ^= 1;
        }
    };

    struct Distortion : Effect {
        static constexpr DSFXDistortion defaults { -18, 15, 2400, 2400, 8000 };
        bool integer_input = false;
        float pole = 0, input = 1, gain = 1, knee = 1;
        float low[max_channels] {};
        Filter post;

        void reset() {
            post = {};
            std::fill_n(low, max_channels, 0.f);
        }

        void set(const DSFXDistortion &p) {
            constexpr float slopes[] = {
                .75f, .5f, .4375f, .35f, .2925f, .25f, .235f, .22f, .1875f, .17f,
                .15625f, .14375f, .13375f, .125f, .12125f, .11375f, .1075f, .101875f, .096875f, .0925f,
                .088125f, .084375f, .080625f, .0775f, .074375f, .071875f, .069375f, .066875f, .064375f, .0625f
            };
            const auto edge = static_cast<unsigned>(std::clamp(p.fEdge, 0.f, 100.f) * 29.f / 100.f);
            const float scale = integer_input ? 1.f : 32768.f;
            knee = std::ldexp(scale, -static_cast<int>(edge));
            gain = scale * slopes[edge] * amplitude(std::clamp(p.fGain, -60.f, 0.f));
            auto angle = [this](float hz) {
                return pi * std::clamp(hz, 100.f, std::min(8000.f, static_cast<float>(rate) / 3.f)) / rate;
            };
            const double blend = std::sqrt(0.8) * std::sin(angle(p.fPreLowpassCutoff));
            pole = static_cast<float>(std::sqrt(1.0 - blend * blend));
            input = static_cast<float>(blend);
            const double center = 2.0 * angle(p.fPostEQCenterFrequency);
            const double width = std::tan(angle(p.fPostEQBandwidth));
            post.a1 = -2.0 * std::cos(center) / (1.0 + width);
            post.a2 = (1.0 - width) / (1.0 + width);
            post.b0 = std::sqrt(1.0 - post.a2 * post.a2) * std::sin(center);
        }

        void frame(float *x) {
            for (unsigned i = 0; i < channels; ++i) {
                low[i] = pole * low[i] + input * x[i];
                const float v = std::abs(low[i]) / knee;
                const float shaped = v < 1.f ? 2.f * v : 2.f + octave_level(v);
                x[i] = gain * post.apply(std::copysign(shaped, low[i]), i);
            }
        }
    };

    struct Delay : Effect {
        std::vector<float> line;
        unsigned length = 0;
        unsigned cursor = 0;
        float mix = 0;
        float feedback = 0;

        void clear(unsigned frames) {
            cursor = 0;
            length = frames + 2;
            line.assign(channels * length, 0.f);
        }

        void advance() {
            if (++cursor == length) {
                cursor = 0;
            }
        }

        float tap(unsigned channel, float delay) const {
            if (!std::isfinite(delay) || length < 3) {
                return 0.f;
            }
            delay = std::clamp(delay, 1.f, static_cast<float>(length - 2));
            const unsigned n = static_cast<unsigned>(delay);
            const unsigned i = (cursor + length - n) % length;
            const float *data = line.data() + channel * length;
            return std::lerp(data[i], data[i ? i - 1 : length - 1], delay - static_cast<float>(n));
        }

        void write(unsigned channel, float x) { line[channel * length + cursor] = x; }
    };

    struct Echo : Delay {
        static constexpr DSFXEcho defaults { 50, 50, 500, 500, 0 };
        float delay[2] { 1, 1 };
        float input = 1;
        float previous[max_channels] {};
        bool pan = false;

        void reset() {
            clear(2 * rate);
            std::fill_n(previous, max_channels, 0.f);
        }

        void set(const DSFXEcho &p) {
            mix = std::clamp(0.01f * p.fWetDryMix, 0.f, 1.f);
            feedback = std::clamp(0.01f * p.fFeedback, 0.f, 1.f);
            input = std::sqrt(1.f - feedback * feedback);
            delay[0] = std::floor(p.fLeftDelay * static_cast<float>(rate) / 1000.f);
            delay[1] = std::floor(p.fRightDelay * static_cast<float>(rate) / 1000.f);
            pan = p.lPanDelay != 0;
        }

        void frame(float *x) {
            for (unsigned i = 0; i < channels; ++i) {
                const unsigned ch = pan && (i ^ 1u) < channels ? (i ^ 1u) : i;
                const float y = tap(ch, delay[ch % 2]);
                write(i, x[i] * input + 0.5f * feedback * (y + previous[i]));
                previous[i] = y;
                x[i] = std::lerp(x[i], y, mix);
            }
            advance();
        }
    };

    template<typename Params>
    struct Modulation : Delay {
        static constexpr bool chorus = std::is_same_v<Params, DSFXChorus>;
        static constexpr Params defaults = chorus
            ? Params{ 50, 10, 25, 1.1f, 1, 16, 3 }
            : Params{ 50, 100, -50, 0.25f, 1, 2, 2 };
        double phase = 0, step = 0, offset[2] {};
        float delay = 2, depth = 0;
        float history[2][max_channels] {};
        unsigned head = 0;
        bool sine = true;

        void reset() {
            clear(rate / 20);
            phase = 0;
            head = 0;
            for (auto &row : history) {
                std::fill_n(row, max_channels, 0.f);
            }
        }

        void set(const Params &p) {
            mix = std::clamp(0.01f * p.fWetDryMix, 0.f, 1.f);
            feedback = std::clamp(0.01f * p.fFeedback, -0.99f, 0.99f);
            const float span = static_cast<float>(rate) * std::clamp(p.fDelay, 0.f, chorus ? 20.f : 4.f) / 1000.f;
            depth = 0.5f * span * std::clamp(0.01f * p.fDepth, 0.f, 1.f);
            delay = 2.f + (chorus ? static_cast<float>(rate) * 0.016f : span);
            step = static_cast<double>(std::clamp(p.fFrequency, 0.f, 10.f)) / rate;
            offset[0] = p.lPhase == 4 ? 0.5 : 0.0;
            offset[1] = p.lPhase == 4
                ? 0.0
                : static_cast<double>(std::clamp(p.lPhase, static_cast<LONG>(0), static_cast<LONG>(4)) - 2) * 0.25;
            if (p.lPhase == 1 || p.lPhase == 3) {
                offset[1] += 0.5 * step;
            }
            sine = p.lWaveform == 1;
        }

        void frame(float *x) {
            for (unsigned i = 0; i < channels; ++i) {
                const double t = phase + offset[i % 2];
                const double lfo = sine ? std::sin(2.0 * pi * t) : 1.0 - 4.0 * std::abs(t - std::floor(t) - 0.5);
                const unsigned ch = chorus ? (i & ~1u) : i;
                const float y = tap(ch, static_cast<float>(delay + depth * lfo));
                if (i == ch) {
                    const float in = chorus && i + 1 < channels ? 0.5f * (x[i] + x[i + 1]) : x[i];
                    write(ch, in + feedback * tap(ch, std::floor(delay)));
                }
                const float dry = chorus ? x[i] : history[head][i];
                history[head][i] = x[i];
                x[i] = std::lerp(dry, y, mix);
            }
            head ^= 1;
            advance();
            phase += step;
            if (phase >= 1.0) {
                phase -= 1.0;
            }
        }
    };

    // Two stereo feedback networks fitted to impulse responses from the
    // Windows Waves DMO.
    struct Waves : Effect {
        static constexpr DSFXWavesReverb defaults { 0, 0, 1000, 0.001f };
        struct Pair {
            float l = 0;
            float r = 0;
        };
        struct Branch {
            struct Cell {
                Pair in;
                Pair out;
            };
            static constexpr float coupling = 0.618033989f;
            std::vector<Cell> ring;
            unsigned cursor = 0, left = 1, right = 1, spread = 1;
            float cross = 0, loop = 0;
            float gain[2] {}, damping[2] {};
            Pair last {};
            bool swap = false;

            void reset(unsigned l, unsigned r, unsigned width, bool reverse) {
                left = l;
                right = r;
                spread = width;
                swap = reverse;
                last = {};
                cursor = 0;
                ring.assign(std::max(l, r) + 2 * width + 1, Cell{});
            }

            void set(float decay, float hf) {
                cross = std::exp(decay * static_cast<float>(spread));
                loop = coupling * coupling * cross * cross;
                for (int i = 0; i < 2; ++i) {
                    const unsigned length = i ? right : left;
                    gain[i] = coupling * std::exp(decay * static_cast<float>(length));
                    damping[i] = 0.5f * (1.f - std::exp(decay * static_cast<float>(length + spread) * (1.f / hf - 1.f)));
                }
            }

            const Cell &tap(unsigned offset) const {
                return ring[cursor >= offset ? cursor - offset : cursor + ring.size() - offset];
            }

            Pair process(Pair x) {
                const unsigned tail = 2 * spread;
                const float l = tap(left).in.l + cross * cross * tap(left + tail).in.l;
                const float r = tap(right).in.r + cross * cross * tap(right + tail).in.r;
                const float s = cross * tap(left + spread).in.l;
                const float t = cross * tap(right + spread).in.r;
                const Pair prev = tap(tail).out;
                Pair y = swap ? Pair{ l - t, r + s } : Pair{ s + r, t - l };
                y.l -= loop * prev.l;
                y.r -= loop * prev.r;
                const Pair send = swap ? Pair{ y.r, -y.l } : y;
                x.l += gain[0] * std::lerp(send.l, last.l, damping[0]);
                x.r += gain[1] * std::lerp(send.r, last.r, damping[1]);
                last = send;
                ring[cursor] = { x, y };
                if (++cursor == ring.size()) {
                    cursor = 0;
                }
                return y;
            }
        };

        Branch branches[max_channels / 2][2];
        float dry = 1;
        float wet = 0;

        void reset() {
            auto frames = [this](unsigned a, unsigned b) {
                return rate == 44100 ? a : static_cast<unsigned>(std::round(b * (rate / 48000.0)));
            };
            for (unsigned i = 0; i < channels; i += 2) {
                branches[i / 2][0].reset(frames(1432, 1558), frames(2255, 2453), frames(553, 602), false);
                branches[i / 2][1].reset(frames(2681, 2917), frames(1703, 1853), frames(658, 716), true);
            }
        }

        void set(const DSFXWavesReverb &p) {
            const float time = std::clamp(p.fReverbTime, 0.001f, 3000.f);
            const float hf = std::clamp(p.fHighFreqRTRatio, 0.001f, 0.999f);
            const float decay = -std::log(1000.f) * 1000.f / (static_cast<float>(rate) * time);
            for (unsigned i = 0; i < channels; i += 2) {
                for (auto &branch : branches[i / 2]) {
                    branch.set(decay, hf);
                }
            }
            const float x = 2.f * std::exp(-155.f / time) - 1.f;
            float scale = 0.f;
            for (float c : { -.02252629f, -.03390483f, .03582797f, .10923421f, .10802718f,
                             -.03504818f, -.39986216f, -.53486968f, 1.02001132f }) {
                scale = scale * x + c;
            }
            const float gain = amplitude(std::clamp(p.fInGain, -96.f, 0.f));
            const float mix = amplitude(std::clamp(p.fReverbMix, -96.f, 0.f));
            dry = gain * std::sqrt(std::max(0.f, 1.f - mix * mix));
            wet = gain * mix * scale;
        }

        void frame(float *x) {
            for (unsigned i = 0; i < channels; i += 2) {
                const Pair input { x[i], i + 1 < channels ? x[i + 1] : x[i] };
                const auto a = branches[i / 2][0].process(input);
                const auto b = branches[i / 2][1].process(input);
                x[i] = dry * input.l + wet * (a.l + b.l);
                if (i + 1 < channels) {
                    x[i + 1] = dry * input.r + wet * (a.r + b.r);
                }
            }
        }
    };

    // Approximate I3DL2 room reverb processing at half rate with early
    // reflections and a 4-line diffuse feedback tank.
    struct Room : Effect {
        static constexpr DSFXI3DL2Reverb defaults {
            -1000, -100, 0, 1.49f, 0.83f, -2602, 0.007f, 200, 0.011f, 100, 100, 5000
        };
        struct Channel {
            std::vector<float> line;
            float input = 0, output = 0;
            unsigned taps[5] {}, late = 0;
        };
        struct Path {
            std::vector<float> line;
            unsigned delay = 0;
            float decay = 0, damping = 0, last = 0;
        };
        Channel channel[max_channels];
        Path tank[max_channels / 2][4];
        bool odd = false;
        unsigned cursor = 0, capacity = 1;
        float pole = 0, early = 0, wet = 0, diffusion = 1;

        void reset() {
            cursor = 0;
            odd = false;
            capacity = rate / 4 + 1;
            for (unsigned i = 0; i < channels; ++i) {
                channel[i].line.assign(capacity, 0.f);
                channel[i].input = 0.f;
                channel[i].output = 0.f;
            }
            for (unsigned i = 0; i < channels; i += 2) {
                for (auto &path : tank[i / 2]) {
                    path.line.assign(rate / 32 + 1, 0.f);
                    path.last = 0.f;
                }
            }
        }

        void set(const DSFXI3DL2Reverb &p) {
            const float hz = static_cast<float>(rate) * 0.5f;
            const float lead = std::clamp(p.flReflectionsDelay, 0.f, 0.3f);
            const float gap = std::clamp(p.flReverbDelay, 0.005f, 0.1f);
            const float hf = amplitude(std::clamp(static_cast<float>(p.lRoomHF) / 100.f, -100.f, 0.f));
            const float cosine = static_cast<float>(std::cos(2.0 * pi * std::clamp(p.flHFReference / hz, 0.001f, 0.49f)));
            const float d = 1.f - hf * hf * cosine;
            const float n = 1.f - hf * hf;
            pole = n / (d + std::sqrt(std::max(0.f, d * d - n * n)));
            const float room = std::clamp(static_cast<float>(p.lRoom) / 100.f, -100.f, 0.f);
            early = amplitude(room + static_cast<float>(p.lReflections) / 100.f);
            wet = amplitude(room + static_cast<float>(p.lReverb) / 100.f);
            diffusion = std::clamp(p.flDiffusion * 0.01f, 0.f, 1.f);

            constexpr float offsets[2][5] {
                { 0.f, .1767f, .3953f, .6899f, .94f },
                { .1077f, .2727f, .5385f, .8306f, .98f }
            };
            for (unsigned i = 0; i < channels; ++i) {
                for (int j = 0; j < 5; ++j) {
                    channel[i].taps[j] = static_cast<unsigned>(hz * (lead + gap * offsets[i % 2][j]));
                }
                channel[i].late = static_cast<unsigned>(hz * (lead + gap + (i % 2 ? 0.f : 0.007f)));
            }

            const float time = std::clamp(p.flDecayTime, 0.1f, 20.f);
            const float ratio = std::clamp(p.flDecayHFRatio, 0.1f, 1.f);
            const float density = 0.5f + 0.005f * std::clamp(p.flDensity, 0.f, 100.f);
            constexpr float lengths[] { .0217f, .0311f, .0367f, .0421f };
            for (unsigned i = 0; i < channels; i += 2) {
                for (int j = 0; j < 4; ++j) {
                    auto &path = tank[i / 2][j];
                    path.delay = static_cast<unsigned>(hz * lengths[j] * density);
                    path.decay = std::pow(0.001f, static_cast<float>(path.delay) / (hz * time));
                    path.damping = 0.5f * (1.f - std::pow(path.decay, 1.f / ratio - 1.f));
                }
            }
            wet *= std::sqrt(std::max(0.f, 1.f - std::pow(0.001f, 0.066f * density / time)));
        }

        void frame(float *x) {
            if (odd) {
                for (unsigned i = 0; i < channels; ++i) {
                    x[i] = channel[i].output;
                }
                odd = false;
                return;
            }
            constexpr float weights[2][5] {
                { .51748f, -.3805f, -.47182f, -.3805f, -.47182f },
                { .538027f, -.4566f, -.3805f, -.4566f, -.3805f }
            };
            float reflections[max_channels] {};
            float send[max_channels] {};
            const unsigned at = cursor % capacity;
            for (unsigned i = 0; i < channels; ++i) {
                auto &ch = channel[i];
                ch.input = std::lerp(x[i], ch.input, pole);
                ch.line[at] = ch.input;
                auto tap = [&](unsigned t) { return ch.line[at >= t ? at - t : at + capacity - t]; };
                for (int j = 0; j < 5; ++j) {
                    reflections[i] += weights[i % 2][j] * tap(ch.taps[j]);
                }
                send[i] = tap(ch.late);
            }
            for (unsigned i = 0; i < channels; i += 2) {
                const float l = send[i];
                const float r = i + 1 < channels ? send[i + 1] : 0.f;
                auto &paths = tank[i / 2];
                const unsigned len = static_cast<unsigned>(paths[0].line.size());
                const unsigned pos = cursor % len;
                float mix[4];
                float sum = 0.f;
                for (int j = 0; j < 4; ++j) {
                    auto &path = paths[j];
                    const float v = path.line[(pos + len - path.delay) % len];
                    mix[j] = path.decay * std::lerp(v, path.last, path.damping);
                    path.last = v;
                    sum += mix[j];
                }
                float out[2] { diffusion * (l - r), diffusion * (l + r) };
                for (int j = 0; j < 4; ++j) {
                    const float v = mix[j] - 0.5f * sum;
                    paths[j].line[pos] = v + 0.5f * (l + (j < 2 ? r : -r));
                    out[j % 2] += (j < 2 ? 1.f : -1.f) * v;
                }
                for (unsigned j = i; j < std::min(i + 2, channels); ++j) {
                    const float y = early * reflections[j] + wet * out[j % 2];
                    x[j] = 0.5f * (channel[j].output + y);
                    channel[j].output = y;
                }
            }
            ++cursor;
            odd = true;
        }
    };
}
