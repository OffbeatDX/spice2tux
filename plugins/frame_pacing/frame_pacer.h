#pragma once

#include <algorithm>
#include <cstdint>

// Decides how long a frame can wait before it reads the controls and still be on time.
//
// The game reads the controls, does its work, sleeps until about 1 ms before the next screen refresh is due
// and calls Present, which returns once the screen has taken the picture. Waiting before the controls are read
// instead of after gives the same frame with newer input. But a frame that takes longer than expected then has
// no sleep left to use up, so the wait leaves room for the slowest recent frame and a margin on top.
//
// M39 and KFC don't sleep: they call Present right after their work, and Present waits for the screen. The frame rate has
// to be known beforehand, but it's clear when Present returned.
//
// All times are in nanoseconds. Nothing here allocates, locks or knows about Windows.
class FramePacer {
public:
    using ns = std::int64_t;

    static constexpr ns ms = 1'000'000;
    // The game presents 1 to 2 ms before the next Present return. Never plan to be later than that.
    static constexpr ns base_margin = 1'200'000;
    static constexpr ns max_margin = 4 * ms;
    static constexpr ns missed_step = ms / 2;       // Added to the margin after a missed frame.
    static constexpr ns margin_relax = 70;          // Taken off again each frame, 0.5 ms in a minute at 120 Hz.
    // Room for the work even if recent frames were faster. Keeps the wait the same for a whole song.
    static constexpr ns min_work = 3 * ms;
    static constexpr ns work_headroom = ms / 4;
    static constexpr ns room_relax = 10'000;        // Per frame, so that the wait never grows with a jump.
    static constexpr ns min_wait = ms / 2;
    static constexpr ns min_first_wait = ms;        // To start again after a pause, so that it doesn't flicker.
    static constexpr int calm_frames = 64;          // Regular frames in a row before waiting.
    static constexpr int min_hold = 512;            // After an early frame in LDJ, about 4 seconds at 120 Hz.
    static constexpr int max_hold = 512 * 512;      // Over half an hour.

    FramePacer() = default;
    // For a game that doesn't sleep, on a screen with this many refreshes a second.
    explicit FramePacer(int rate) : period_(rate == 120 || rate == 60 ? ns(1'000'000'000 / rate) : 0) {}

    struct Stats {
        std::uint64_t frames = 0;
        std::uint64_t waited = 0;
        std::uint64_t missed = 0;                   // Late frames that had waited.
        ns wait_total = 0;
    };

    // Why it stopped waiting for a while. For loading, a frame took much longer than the ones it can judge. That also
    // happens when something holds up the whole game.
    enum class Cause { loading, slow, late, early, drift, no_room };
    static constexpr int causes = 6;

    struct Pause {
        ns start = 0;
        ns interval = 0;                            // Of the frame before.
        ns work = 0;
        std::uint32_t frames = 0;
        Cause cause = Cause::loading;
    };
    static constexpr std::uint32_t max_pauses = 256;

    // The game leaves out its sleep once a frame has taken all but the last millisecond, counted from when Present
    // returned. Could such a frame be over?
    bool slow_frame_over(ns now) const {
        return period_ && now - returned() > period_ - ms * 3 / 2;
    }

    // A frame starts: Present has returned and the controls haven't been read yet.
    // Returns the time to wait until, or 0 to let the game do its own sleep.
    ns frame_start(ns now) { return frame_start(now, now); }

    // The same if it's known when Present returned. The game can do something else before a frame starts.
    ns frame_start(ns now, ns returned) {
        const bool had_waited = waiting_;
        const ns interval = returned - start_;
        const ns work = slept_ || work_known_ ? work_ : now - work_start_;
        Cause cause = Cause::loading;
        const ns until = plan(now, returned, cause);
        if (until) {
            pause_ = nullptr;
            return until;
        }
        if (had_waited) {
            ++cause_counts_[static_cast<int>(cause)];
            pause_ = &pauses_[pause_count_++ % max_pauses];
            *pause_ = { now, interval, work, 0, cause };
        }
        if (pause_) {
            ++pause_->frames;
        }
        return 0;
    }

    // The wait that frame_start asked for is over.
    void wait_done(ns now) {
        waited_ = now - work_start_;
        work_start_ = now;
        ++stats_.waited;
        stats_.wait_total += waited_;
    }

    // The game wants to sleep before it calls Present. Returns true if this frame has already waited instead.
    bool before_present(ns now, unsigned sleep_ms) {
        work_ = now - work_start_;
        slept_ = true;
        // It asks for 1000 / fps - time since Present returned - 1, rounded down. That gives away its frame rate, which
        // doesn't change once it runs, and after that when Present returned.
        const ns rest = sleep_ms * ms + ms;
        if (calm_) {
            // Move forward slowly, because Present can also return late once. Frames usually start a moment after it, so
            // ignore a small difference the other way. Following that would make the wait less regular.
            const ns earliest = now + rest - period_;
            if (due_ < earliest) {
                due_ += (earliest - due_) / 16;
            } else if (due_ > earliest + ms + start_noise) {
                due_ = earliest + ms;
            }
        } else if (const ns least = now - start_ + rest;
                !period_ || least > period_ + ms / 4 || least < period_ * 3 / 5) {
            // Less the rounding, and the time from Present to the start of the frame.
            period_ = 0;
            for (const ns known : {ns(1'000'000'000 / 120), ns(1'000'000'000 / 60)}) {
                if (least > known * 17 / 20 && least < known + ms / 4) {
                    period_ = known;
                }
            }
        }
        return waiting_;
    }

    // The same for a game that doesn't sleep.
    void before_present(ns now) {
        work_ = now - work_start_;
        work_known_ = true;
        if (calm_ && due_ < start_) {
            due_ += (start_ - due_) / 16;
        }
    }

    const Stats &stats() const { return stats_; }
    std::uint64_t pause_count(Cause cause) const { return cause_counts_[static_cast<int>(cause)]; }

    // The last pauses, oldest first.
    std::uint32_t pauses() const { return std::min(pause_count_, max_pauses); }
    const Pause &pause(std::uint32_t i) const { return pauses_[(pause_count_ - pauses() + i) % max_pauses]; }

private:
    static constexpr int blocks = 8;
    static constexpr int block_frames = 64;
    static constexpr ns start_noise = 300'000;

    // `now` is when Present returned, as far as that's known, and `begin` when the frame starts.
    ns plan(ns begin, ns now, Cause &cause) {
        const ns interval = now - start_;
        const bool first = start_ == 0;
        const bool had_waited = waiting_;
        const bool work_known = work_known_;
        // Too slow for the game to want any sleep. If its work is known, late and too slow to be on time without a wait.
        const bool long_work = work_known ? work_ > period_ - ms / 2 && interval > period_ * 5 / 4 : !slept_;
        start_ = now;
        work_start_ = begin;
        slept_ = waiting_ = work_known_ = false;
        ++stats_.frames;
        if (first || !period_) {
            calm_ = 0;
            return 0;
        }

        // Frames that are too slow even without a wait, such as on loading screens, say nothing about the next ones.
        const bool loading = interval > period_ * 5 / 2 || (long_work && (work_known || !had_waited));
        if (!loading) {
            // LDJ only leaves out its sleep in the last millisecond, so then assume it took all there was.
            add_work(long_work ? period_ - waited_ : work_);
            if (had_waited && interval > period_ * 3 / 2) {
                ++stats_.missed;
                margin_ = std::min(margin_ + missed_step, max_margin);
            }
        }
        // Present returns when the screen takes the picture, and the frame starts right after that or a bit later. The
        // one before may have started late too, so compare with when this one was due.
        const ns error = calm_ ? now - due_ - average_ : interval - period_;
        // Present came back early. If the screen is faster than the game, only the game's own sleep keeps the pace.
        // It can also be a hiccup, so try again later, but less and less often. A game that doesn't sleep has nothing to
        // lose: Present alone keeps its pace, and the launcher checked the screen's rate.
        if (had_waited && !work_known && interval > 0 && error < -period_ / 8) {
            hold_ = next_hold_;
            next_hold_ = std::min(next_hold_ * 8, max_hold);
        }
        hold_ = std::max(hold_ - 1, 0);
        // Once it's calm, a late start is fine as long as the screen can't have skipped a refresh. The picture is still
        // due at the same time, so this frame only waits less.
        const ns too_late = calm_ >= calm_frames ? period_ / 3 : period_ / 8;
        if (long_work || error > too_late || error < -period_ / 8) {
            calm_ = 0;
            cause = loading ? Cause::loading : long_work ? Cause::slow : error > 0 ? Cause::late : Cause::early;
            return 0;
        }

        if (calm_++ == 0) {
            due_ = now;
            average_ = period_;
        } else {
            // Not exactly the game's rate, 59.94 Hz for example. A late start makes one interval long and a later one
            // short, so limit both.
            average_ += std::clamp(interval - average_, -start_noise, start_noise) / 32;
            due_ += average_;
            // Follow early returns at once, and slightly late ones slowly. Anything later says more about the PC than
            // about the screen. If the screen did move, before_present notices.
            if (now < due_) {
                due_ = now;
            } else if (now - due_ < start_noise) {
                due_ += (now - due_) / 16;
            }
        }
        margin_ = std::max(margin_ - margin_relax, base_margin);
        const ns drift = average_ - period_;
        if (hold_ || calm_ < calm_frames || drift > period_ / 64 || drift < -period_ / 64) {
            cause = Cause::drift;
            return 0;
        }

        const ns needed = std::max(slowest() + work_headroom, min_work) + margin_;
        room_ = std::max(needed, room_ - room_relax);
        const ns until = due_ + average_ - room_;
        if (until - begin < (had_waited ? min_wait : min_first_wait)) {
            cause = Cause::no_room;
            return 0;
        }
        waiting_ = true;
        return until;
    }

    // About when Present last returned.
    ns returned() const { return calm_ ? due_ : start_; }

    // The slowest of the last 450 to 512 frames, about 4 seconds at 120 Hz.
    void add_work(ns work) {
        if (block_count_ == block_frames) {
            block_count_ = 0;
            block_ = (block_ + 1) % blocks;
            work_max_[block_] = 0;
        }
        ++block_count_;
        work_max_[block_] = std::max(work_max_[block_], std::min(work, period_));
    }

    ns slowest() const { return *std::max_element(work_max_, work_max_ + blocks); }

    ns start_ = 0;          // When the last frame started.
    ns work_start_ = 0;     // The same, after the wait.
    ns work_ = 0;
    ns waited_ = 0;
    ns period_ = 0;         // From the game's own frame rate, or 0 while that's unknown.
    ns due_ = 0;            // When this frame should have started.
    ns average_ = 0;        // Of the time between frames.
    ns margin_ = base_margin;
    ns room_ = 0;           // Kept free after the wait for the work and the margin.
    ns work_max_[blocks] {};
    int block_ = 0;
    int block_count_ = 0;
    int calm_ = 0;
    int hold_ = 0;          // Frames left before it may wait again.
    int next_hold_ = min_hold;
    bool slept_ = false;
    bool work_known_ = false;  // For a game that doesn't sleep.
    bool waiting_ = false;
    Stats stats_;
    Pause pauses_[max_pauses] {};
    Pause *pause_ = nullptr;  // The current one, if it's kept.
    std::uint32_t pause_count_ = 0;
    std::uint64_t cause_counts_[causes] {};
};
