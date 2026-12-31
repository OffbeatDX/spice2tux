// Checks that the DirectSound effects still sound the same, and that bad samples and fading
// tails don't upset them. Run it with --print to get the reference values of the current code.
#include "dsdmo_dsp.h"

#include <cstdio>
#include <cstring>
#include <limits>

using namespace spice_dsdmo;

namespace {
    constexpr unsigned block = 16;
    constexpr unsigned parts = 6;
    constexpr unsigned part_blocks = 1024;
    bool print = false;
    int failures = 0;

    void check(bool ok, const char *name, const char *what) {
        if (!ok) {
            std::printf("%s: %s\n", name, what);
            ++failures;
        }
    }

    struct Random {
        uint32_t state = 0x2545f491;
        uint32_t next() {
            state ^= state << 13;
            state ^= state >> 17;
            state ^= state << 5;
            return state;
        }
        float sample() { return static_cast<float>(static_cast<int32_t>(next()) >> 8) / 8388608.f; }
    };

    // A function of its own, so that no arithmetic moves out of the guarded part.
    template<class Dsp>
    [[gnu::noinline]] void process(Dsp &dsp, float *data) {
        for (unsigned i = 0; i < block; ++i) {
            dsp.frame(data + 2 * i);
        }
    }

    // The compressor only sets in at the levels of 16-bit samples.
    template<class Dsp>
    struct Integer : Dsp {
        Integer() { this->integer_input = true; }
    };

    template<class Dsp>
    void prepare(Dsp &dsp) {
        dsp.reset();
        dsp.set(Dsp::defaults);
    }

    // Noise in the first half of every part, then silence. The settings change after every
    // two parts while sound is playing. Each reference value weighs all samples of a part.
    template<class Dsp, class Params>
    void compare(const char *name, const Params &second, const Params &third, const double (&expected)[parts]) {
        Dsp dsp;
        prepare(dsp);
        Random noise;
        Random weight { 0x9e3779b9 };
        if (print) {
            std::printf("%s {", name);
        }
        for (unsigned part = 0; part < parts; ++part) {
            double sum = 0;
            double energy = 0;
            for (unsigned b = 0; b < part_blocks; ++b) {
                float data[2 * block];
                for (float &x : data) {
                    x = b < part_blocks / 2 ? 0.5f * noise.sample() : 0.f;
                }
                if (b == part_blocks / 4 && (part == 2 || part == 4)) {
                    dsp.set(part == 2 ? second : third);
                }
                process(dsp, data);
                for (const float x : data) {
                    sum += weight.next() & 1 ? x : -x;
                    energy += static_cast<double>(x) * x;
                }
            }
            if (print) {
                std::printf(" %.9g,", sum);
            } else if (!(std::abs(sum - expected[part]) <= 1e-5 * std::sqrt(energy))) {
                std::printf("%s: part %u is %.9g instead of %.9g\n", name, part, sum, expected[part]);
                ++failures;
            }
        }
        if (print) {
            std::printf(" }\n");
        }
    }

    template<class Dsp>
    void survive_bad_samples(const char *name) {
        constexpr float bad[] {
            std::numeric_limits<float>::quiet_NaN(), std::numeric_limits<float>::infinity(),
            -std::numeric_limits<float>::infinity()
        };
        Dsp dsp;
        Dsp clean;
        prepare(dsp);
        prepare(clean);
        Random noise;
        bool same = true;
        for (unsigned b = 0; b < 4096; ++b) {
            float data[2 * block];
            float reference[2 * block];
            for (unsigned i = 0; i < 2 * block; ++i) {
                const bool broken = b % 512 == 7 && i < 6;
                const float x = 0.5f * noise.sample();
                data[i] = finite_or_zero(broken ? bad[i % 3] : x);
                reference[i] = broken ? 0.f : x;
            }
            process(dsp, data);
            process(clean, reference);
            same = same && std::memcmp(data, reference, sizeof(data)) == 0;
        }
        check(same, name, "a bad sample is still heard");
    }

    // Without denormals, tails have to stay the same to far below anything audible.
    template<class Dsp, class Params>
    void fade_out(const char *name, const Params &settings) {
#ifdef __SSE2__
        Dsp plain;
        Dsp flushed;
        prepare(plain);
        prepare(flushed);
        plain.set(settings);
        flushed.set(settings);
        Random noise;
        const unsigned mode = _mm_getcsr() & ~0x3fu;
        float largest = 0;
        unsigned denormals = 0;
        for (unsigned b = 0; b < 16 * part_blocks; ++b) {
            float a[2 * block];
            float c[2 * block];
            for (unsigned i = 0; i < 2 * block; ++i) {
                a[i] = c[i] = b < part_blocks ? 0.5f * noise.sample() : 0.f;
            }
            process(plain, a);
            {
                const FlushDenormals flush;
                process(flushed, c);
            }
            for (unsigned i = 0; i < 2 * block; ++i) {
                largest = std::max(largest, std::abs(a[i] - c[i]));
                denormals += std::fpclassify(c[i]) == FP_SUBNORMAL;
            }
        }
        check(largest < 1e-30f, name, "flushing denormals changes the sound");
        check(!denormals, name, "still puts out denormals");
        check((_mm_getcsr() & ~0x3fu) == mode, name, "leaves the rounding mode changed");
#else
        (void)name;
        (void)settings;
#endif
    }

    template<class Dsp, class Params>
    void test(const char *name, const Params &second, const Params &third, const double (&expected)[parts]) {
        compare<Dsp>(name, second, third, expected);
        if (!print) {
            survive_bad_samples<Dsp>(name);
            fade_out<Dsp>(name, second);
        }
    }
}

int main(int argc, char **argv) {
    print = argc > 1 && !std::strcmp(argv[1], "--print");
    test<Equalizer>("ParamEq", DSFXParamEq { 120, 24, 9 }, DSFXParamEq { 3000, 6, -15 },
        { -64.6122949, 109.40435, 127.054176, 82.3020972, -51.4961445, -28.7178091 });
    test<Compressor>("Compressor", DSFXCompressor { 6, 0.5f, 60, -50, 20, 2 }, DSFXCompressor { -6, 80, 900, -30, 2, 0 },
        { -30.9015168, 102.684186, -51.3206126, -85.0608436, -15.6583647, -1.31046099 });
    test<Integer<Compressor>>("Compressor16", DSFXCompressor { 6, 0.5f, 60, -50, 20, 2 }, DSFXCompressor { -6, 80, 900, -30, 2, 0 },
        { -24.668921, 79.0907931, -33.1956899, 0.531585611, 3.28452961, -2.21452448 });
    test<Gargle>("Gargle", DSFXGargle { 7, DSFXGARGLE_WAVE_SQUARE }, DSFXGargle { 333, DSFXGARGLE_WAVE_TRIANGLE },
        { -28.757458, 58.8724407, 36.5339765, 51.5966707, -20.2869366, -26.1631984 });
    test<Modulation<DSFXChorus>>("Chorus", DSFXChorus { 80, 60, -40, 3, 0, 9, 1 }, DSFXChorus { 30, 90, 70, 0.3f, 1, 20, 4 },
        { -27.8470394, 45.0366678, 20.1874866, 19.5319129, -8.65038122, -41.9246899 });
    test<Modulation<DSFXFlanger>>("Flanger", DSFXFlanger { 70, 40, 80, 2, 0, 4, 3 }, DSFXFlanger { 40, 90, -90, 7, 1, 1, 0 },
        { -11.9313108, 57.7180079, -31.5364649, -2.0060956, -49.0437629, 7.69613268 });
    test<Echo>("Echo", DSFXEcho { 60, 40, 120, 70, 1 }, DSFXEcho { 30, 70, 11, 250, 0 },
        { -32.3061475, 69.5411871, -24.832234, 42.4603244, -20.2303767, -31.3390835 });
    test<Distortion>("Distortion", DSFXDistortion { -10, 60, 900, 3000, 5000 }, DSFXDistortion { -30, 95, 6000, 500, 1200 },
        { 40.5476097, -183.500513, 595843.517, 1202169.33, -417245.204, 38095.606 });
    test<Integer<Distortion>>("Distortion16", DSFXDistortion { -10, 20, 900, 3000, 5000 }, DSFXDistortion { -30, 0, 6000, 500, 1200 },
        { 21.8915384, -60.9971427, 110.660406, 203.097999, -101.947542, -0.182406811 });
    test<Waves>("WavesReverb", DSFXWavesReverb { -3, -6, 300, 0.5f }, DSFXWavesReverb { -1, -12, 2500, 0.9f },
        { -89.654607, 55.8624845, 30.6834929, -2.96861288, -36.9921465, -48.4177264 });
    test<Room>("I3DL2Reverb",
        DSFXI3DL2Reverb { -300, -500, 0, 0.6f, 0.4f, -900, 0.02f, 100, 0.03f, 60, 40, 3000 },
        DSFXI3DL2Reverb { -100, -50, 0, 3, 0.9f, -300, 0.001f, -200, 0.08f, 100, 100, 5000 },
        { -5.67451368, 14.7634952, 5.5580524, -23.8391593, 16.0817091, 11.3636787 });
    if (failures) {
        return 1;
    }
    if (!print) {
        std::puts("DirectSound effects: OK");
    }
}
