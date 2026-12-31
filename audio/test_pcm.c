#include <assert.h>
#include <stdint.h>
#include <string.h>
#include "pcm_ring.h"

static struct pcm_ring ring;

static void fill_ramp(struct stereo_frame *buf, uint32_t count, int32_t start) {
    for (uint32_t i = 0; i < count; ++i) {
        buf[i].left = start + (int32_t)i;
        buf[i].right = -(start + (int32_t)i);
    }
}

static void test_basic_push_pull(void) {
    memset(&ring, 0, sizeof(ring));
    ring.magic = PCM_MAGIC;
    ring.rate = 44100;
    ring.quantum = 32;
    ring.block = 64;
    ring.reserve = PCM_DEFAULT_RESERVE;
    pcm_store(&ring.running, 1);

    bool started = false;
    struct stereo_frame in[64], out[32];

    // Before reaching reserve (128 frames), consumer outputs silence.
    fill_ramp(in, 64, 1);
    assert(pcm_push(&ring, in, 64) == 0);
    pcm_pull(&ring, &started, out, 32);
    assert(!started);
    assert(out[0].left == 0 && out[31].right == 0);
    assert(pcm_queued(&ring) == 64);

    // Push second block -> reaches 128 frames -> starts streaming.
    fill_ramp(in, 64, 65);
    assert(pcm_push(&ring, in, 64) == 64);
    pcm_pull(&ring, &started, out, 32);
    assert(started);
    assert(out[0].left == 1 && out[0].right == -1);
    assert(out[31].left == 32 && out[31].right == -32);
    assert(pcm_queued(&ring) == 96);
}

static void test_wraparound(void) {
    memset(&ring, 0, sizeof(ring));
    ring.rate = 48000;
    ring.block = 64;
    ring.reserve = PCM_DEFAULT_RESERVE;
    pcm_store(&ring.running, 1);

    // Place cursors right near uint32_t wraparound boundary.
    const uint32_t base = UINT32_MAX - 95u;
    pcm_store(&ring.consumed, base);
    pcm_store(&ring.written, base);

    struct stereo_frame in[192], out[128];
    fill_ramp(in, 192, 1000);
    assert(pcm_push(&ring, in, 192) == 0);
    assert(pcm_queued(&ring) == 192);

    bool started = false;
    // Target for n=128 with block=64 is 192 frames -> starts immediately.
    pcm_pull(&ring, &started, out, 128);
    assert(started);
    for (uint32_t i = 0; i < 128; ++i) {
        assert(out[i].left == 1000 + (int32_t)i);
        assert(out[i].right == -(1000 + (int32_t)i));
    }
    assert(pcm_queued(&ring) == 64);
    pcm_pull(&ring, &started, out, 64);
    assert(started);
    for (uint32_t i = 0; i < 64; ++i) {
        assert(out[i].left == 1128 + (int32_t)i);
        assert(out[i].right == -(1128 + (int32_t)i));
    }
    assert(pcm_queued(&ring) == 0);
}

static void test_flush_and_underrun(void) {
    memset(&ring, 0, sizeof(ring));
    ring.rate = 44100;
    ring.block = 32;
    ring.reserve = PCM_DEFAULT_RESERVE;
    pcm_store(&ring.running, 1);

    struct stereo_frame in[128], out[64];
    fill_ramp(in, 128, 1);
    pcm_push(&ring, in, 128);

    bool started = false;
    pcm_pull(&ring, &started, out, 64);
    assert(started);
    pcm_pull(&ring, &started, out, 64);
    assert(started);

    // Pull with 0 frames available -> underrun recorded, started cleared.
    pcm_pull(&ring, &started, out, 64);
    assert(!started);
    assert(pcm_load(&ring.underruns) == 1);
    assert(pcm_load(&ring.missing) == 64);

    // Flush protocol (state == 2 -> consumer catches up consumed and clears running to 0).
    pcm_push(&ring, in, 32);
    assert(pcm_queued(&ring) == 32);
    pcm_store(&ring.running, 2);
    pcm_pull(&ring, &started, out, 32);
    assert(!started);
    assert(pcm_load(&ring.running) == 0);
    assert(pcm_queued(&ring) == 0);
}

static void test_resume(void) {
    memset(&ring, 0, sizeof(ring));
    ring.block = 16;
    ring.reserve = pcm_reserve(ring.block);
    pcm_store(&ring.running, 1);
    bool started = false;
    struct stereo_frame in[64], out[16];
    fill_ramp(in, 64, 1);

    // The first start waits for the whole queue, and that silence isn't a dropout.
    pcm_push(&ring, in, 48);
    pcm_pull(&ring, &started, out, 16);
    assert(!started && !pcm_load(&ring.missing));
    pcm_push(&ring, in + 48, 16);
    for (int i = 0; i < 4; ++i) {
        pcm_pull(&ring, &started, out, 16);
        assert(started && out[0].left == 1 + 16 * i);
    }

    // After a dropout a cycle and a block are enough. Silence until then counts as missing.
    pcm_pull(&ring, &started, out, 16);
    assert(!started && pcm_load(&ring.underruns) == 1 && pcm_load(&ring.missing) == 16);
    pcm_push(&ring, in, 16);
    pcm_pull(&ring, &started, out, 16);
    assert(!started && !out[0].left && pcm_load(&ring.underruns) == 1 && pcm_load(&ring.missing) == 32);
    pcm_push(&ring, in + 16, 16);
    pcm_pull(&ring, &started, out, 16);
    assert(started && out[0].left == 1 && pcm_load(&ring.missing) == 32);
}

static void test_reserve(void) {
    assert(pcm_reserve(16) == 64 && pcm_reserve(32) == 128 && pcm_reserve(1024) == 128);
    memset(&ring, 0, sizeof(ring));
    ring.block = 16;
    ring.reserve = pcm_reserve(ring.block);
    assert(pcm_target(&ring, 16) == 64);
    assert(pcm_target(&ring, 128) == 144);
}

int main(void) {
    assert(pcm_quantum_valid(16) && pcm_quantum_valid(32) && pcm_quantum_valid(1024));
    assert(!pcm_quantum_valid(0) && !pcm_quantum_valid(24) && !pcm_quantum_valid(2048));
    assert(pcm_block_valid(16) && pcm_block_valid(32) && pcm_block_valid(64) && pcm_block_valid(1024));
    assert(!pcm_block_valid(8) && !pcm_block_valid(48));
    assert(pcm_rate_valid(44100) && pcm_rate_valid(48000) && !pcm_rate_valid(96000));

    test_basic_push_pull();
    test_wraparound();
    test_flush_and_underrun();
    test_resume();
    test_reserve();
    return 0;
}
