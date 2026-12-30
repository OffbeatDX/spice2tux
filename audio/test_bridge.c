// Tests for the parts of the bridge that change other things: sound cards and thread priorities.
#define _GNU_SOURCE
#include <assert.h>
#include <pthread.h>
#include <semaphore.h>
#include <sys/prctl.h>

#include "priority.h"
#include "usb_queue_size.h"

static struct usb_queue_size size(uint32_t period, uint32_t count) {
    return (struct usb_queue_size){ .period = period, .count = count };
}

static void check_size(uint32_t quantum, struct usb_queue_size old, uint32_t period, uint32_t count) {
    const struct usb_queue_size new = usb_queue_size(quantum, old);
    assert(new.period == period && new.count == count);
}

static void test_usb_queue_cycle(void) {
    // 44.1 kHz on a 48 kHz card gets 14 or 15 frames for a cycle of 16.
    assert(usb_queue_cycle(16, 48000, 14, 44100, 48000) == 16);
    assert(usb_queue_cycle(16, 48000, 15, 44100, 48000) == 16);
    assert(usb_queue_cycle(16, 48000, 16, 48000, 96000) == 32);
    assert(usb_queue_cycle(16, 48000, 15, 44100, 192000) == 64);
    assert(usb_queue_cycle(16, 48000, 15, 44100, 44100) == 15);
    // A fixed quantum, and another app that wants less for now.
    assert(usb_queue_cycle(16, 48000, 1024, 48000, 48000) == 1024);
    assert(usb_queue_cycle(64, 48000, 16, 48000, 48000) == 64);
}

static void test_usb_queue_size(void) {
    check_size(16, size(0, 0), 32, 4);
    check_size(32, size(0, 0), 32, 6);
    check_size(64, size(0, 0), 32, 10);
    check_size(128, size(0, 0), 64, 10);
    check_size(1024, size(0, 0), 512, 10);
    // Long periods from a desktop setup shrink, and shorter ones stay.
    check_size(16, size(1024, 0), 32, 4);
    check_size(128, size(32, 0), 32, 18);
    // What the player set up stays if it's as short, or if the card runs another way.
    check_size(16, size(32, 4), 32, 4);
    check_size(16, size(32, 3), 32, 3);
    check_size(16, size(32, 5), 32, 4);
    struct usb_queue_size fixed = size(256, 3);
    fixed.fixed = true;
    check_size(16, fixed, 256, 3);
}

static sem_t named;
static volatile bool spin, stop;

static void *mixer(void *data) {
    prctl(PR_SET_NAME, "s2t-sound-test");
    *(pid_t *)data = gettid();
    sem_post(&named);
    while (!stop) {
        if (!spin) {
            usleep(1000);
        }
    }
    return NULL;
}

static void *busy(void *data) {
    (void)data;
    while (!stop) {
    }
    return NULL;
}

static void test_priority(void) {
    struct priority p = { .name = "s2t-sound-test" };
    pthread_t thread, other;
    pid_t id = 0;
    sem_init(&named, 0, 0);
    assert(!pthread_create(&other, NULL, busy, NULL));  // Another part of the game, which can be as busy as it wants.
    assert(!pthread_create(&thread, NULL, mixer, &id));
    sem_wait(&named);

    priority_find(&p);
    assert(p.count == 1 && p.threads[0].id == id);

    // Whether real-time priorities are allowed depends on the account.
    const bool realtime = priority_raise(&p) == 1;
    assert(p.raised == realtime);
    assert(((sched_getscheduler(id) & ~SCHED_RESET_ON_FORK) == SCHED_FIFO) == realtime);
    assert(sched_getscheduler(gettid()) == SCHED_OTHER);

    // A thread that waits stays. One that never does goes back to normal, until it behaves.
    const unsigned long limit = (unsigned long)sysconf(_SC_CLK_TCK) * 50u / 1000u * 6u / 10u;
    for (int i = 0; i < 8; ++i) {
        assert(!priority_check(&p, limit) && p.raised == realtime);
        usleep(50000);
    }
    spin = true;
    for (int i = 0; i < 100 && !p.lowered && realtime; ++i) {
        usleep(50000);
        priority_check(&p, limit);
    }
    assert(p.lowered == realtime && !p.raised);
    assert((sched_getscheduler(id) & ~SCHED_RESET_ON_FORK) == SCHED_OTHER);
    spin = false;
    for (int i = 0; i < 100 && !p.raised && realtime; ++i) {
        usleep(50000);
        priority_check(&p, limit);
    }
    assert(p.raised == realtime);

    priority_lower(&p);
    assert(!p.raised && (sched_getscheduler(id) & ~SCHED_RESET_ON_FORK) == SCHED_OTHER);
    stop = true;
    pthread_join(thread, NULL);
    pthread_join(other, NULL);
    for (int i = 0; i < 1000 && priority_same(&p.threads[0]); ++i) {
        usleep(1000);  // Linux clears an ended thread away a moment later.
    }
    assert(!priority_same(&p.threads[0]));
    assert(!priority_raise(&p));
}

int main(void) {
    test_usb_queue_cycle();
    test_usb_queue_size();
    test_priority();
    return 0;
}
