#pragma once

// Gives the game's sound threads a real-time priority, just below PipeWire's own.
//
// Wine can only make threads "nicer", so any busy program can hold up the sound for several milliseconds. Threads
// that ask for more give themselves a name (see audio_threads.h), and this finds them. Linux lets a program do this
// when the player's account may use real-time priorities, which most audio setups allow. Otherwise the threads get
// shorter time slices, so that Linux at least starts them sooner.
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#include "pcm_ring.h"

#define PRIORITY_LEVEL 60  // PipeWire uses 88 for itself and 83 for programs.
#define PRIORITY_THREADS 8
#define PRIORITY_CHECK_MS 250

struct priority {
    char name[16];
    pid_t threads[PRIORITY_THREADS];
    unsigned long ticks[PRIORITY_THREADS];  // CPU time they had used at the last check.
    unsigned count;
    bool raised;
    bool lowered;  // Taken back at least once.
    unsigned streak;  // Checks in a row that call for a change.
};

static inline bool priority_named(const struct priority *p, int task_dir, const char *tid) {
    char path[32];
    char name[32] = {0};
    if ((size_t)snprintf(path, sizeof(path), "%s/comm", tid) >= sizeof(path)) {
        return false;
    }
    const int fd = openat(task_dir, path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    const ssize_t size = read(fd, name, sizeof(name) - 1);
    close(fd);
    if (size <= 0) {
        return false;
    }
    name[strcspn(name, "\n")] = 0;
    return !strcmp(name, p->name);
}

// Threads can end at any time and Linux reuses their numbers.
static inline bool priority_still_named(const struct priority *p, pid_t thread) {
    char tid[16];
    snprintf(tid, sizeof(tid), "%d", (int)thread);
    const int proc = open("/proc", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (proc < 0) {
        return false;
    }
    const bool named = priority_named(p, proc, tid);
    close(proc);
    return named;
}

static inline void priority_find(struct priority *p) {
    p->count = 0;
    memset(p->ticks, 0, sizeof(p->ticks));
    DIR *proc = opendir("/proc");
    if (!proc) {
        return;
    }
    const uid_t user = geteuid();
    for (struct dirent *process; (process = readdir(proc)) && p->count < PRIORITY_THREADS;) {
        struct stat st;
        char path[300];
        if (!isdigit((unsigned char)process->d_name[0]) ||
                fstatat(dirfd(proc), process->d_name, &st, 0) || st.st_uid != user) {
            continue;
        }
        snprintf(path, sizeof(path), "/proc/%s/task", process->d_name);
        DIR *tasks = opendir(path);
        if (!tasks) {
            continue;
        }
        for (struct dirent *task; (task = readdir(tasks)) && p->count < PRIORITY_THREADS;) {
            if (isdigit((unsigned char)task->d_name[0]) && priority_named(p, dirfd(tasks), task->d_name)) {
                p->threads[p->count++] = (pid_t)atoi(task->d_name);
            }
        }
        closedir(tasks);
    }
    closedir(proc);
}

static inline bool priority_realtime(pid_t thread) {
    struct sched_param level = { .sched_priority = PRIORITY_LEVEL };
    if (!sched_setscheduler(thread, SCHED_FIFO | SCHED_RESET_ON_FORK, &level)) {
        return true;
    }
    struct rlimit limit;
    if (errno != EPERM || prlimit(thread, RLIMIT_RTPRIO, NULL, &limit) || !limit.rlim_cur ||
            limit.rlim_cur >= PRIORITY_LEVEL) {
        return false;
    }
    level.sched_priority = (int)limit.rlim_cur;
    return !sched_setscheduler(thread, SCHED_FIFO | SCHED_RESET_ON_FORK, &level);
}

// `slice` in nanoseconds. 0 picks Linux's default. Older kernels ignore it.
static inline void priority_normal(pid_t thread, uint64_t slice) {
    struct {
        uint32_t size, policy;
        uint64_t flags;
        int32_t nice;
        uint32_t level;
        uint64_t runtime, deadline, period;
    } attributes = {
        .size = 48,
        .policy = SCHED_OTHER,
        .flags = 1,  // SCHED_FLAG_RESET_ON_FORK, which can't be taken back.
        .runtime = slice,
    };
    errno = 0;
    const int nice = getpriority(PRIO_PROCESS, (id_t)thread);
    attributes.nice = errno ? 0 : nice;
    syscall(SYS_sched_setattr, thread, &attributes, 0u);
}

static inline void priority_lower(struct priority *p) {
    for (unsigned i = 0; p->raised && i < p->count; ++i) {
        if (priority_still_named(p, p->threads[i])) {
            priority_normal(p->threads[i], 0);
        }
    }
    p->raised = false;
    p->streak = 0;
}

// Returns how many threads have a real-time priority now.
static inline unsigned priority_raise(struct priority *p) {
    unsigned realtime = 0;
    for (unsigned i = 0; i < p->count; ++i) {
        if (!priority_still_named(p, p->threads[i])) {
            continue;
        }
        if (priority_realtime(p->threads[i])) {
            ++realtime;
        } else {
            priority_normal(p->threads[i], 100000);
        }
    }
    p->raised = realtime > 0;
    p->streak = 0;
    return realtime;
}

static inline unsigned long priority_ticks(pid_t thread) {
    char path[40];
    char text[512];
    snprintf(path, sizeof(path), "/proc/%d/stat", (int)thread);
    FILE *file = fopen(path, "re");
    if (!file) {
        return 0;
    }
    const size_t size = fread(text, 1, sizeof(text) - 1, file);
    fclose(file);
    text[size] = 0;
    // The name before this can hold spaces.
    const char *rest = strrchr(text, ')');
    unsigned long user = 0;
    unsigned long system = 0;
    if (!rest || sscanf(rest, ") %*c %*d %*d %*d %*d %*d %*u %*u %*u %*u %*u %lu %lu", &user, &system) != 2) {
        return 0;
    }
    return user + system;
}

// A thread with a real-time priority that never waits keeps a CPU to itself, and could hold up the very thread it's
// waiting for. Making sound takes a few percent of a CPU, so go back to normal at most of one, until that's over.
// `limit` is most of a CPU in clock ticks per call. Returns whether something changed.
static inline bool priority_check(struct priority *p, unsigned long limit) {
    bool busy = false;
    for (unsigned i = 0; i < p->count; ++i) {
        const unsigned long ticks = priority_ticks(p->threads[i]);
        busy = busy || (p->ticks[i] && ticks > p->ticks[i] && ticks - p->ticks[i] >= limit);
        p->ticks[i] = ticks;
    }
    if (!p->raised && !p->lowered) {
        return false;  // Not allowed in the first place.
    }
    p->streak = busy == p->raised ? p->streak + 1u : 0u;
    if (p->raised && p->streak >= 2u) {
        priority_lower(p);
        p->lowered = true;
        return true;
    }
    return !p->raised && p->streak >= 20u && priority_raise(p) > 0;
}
