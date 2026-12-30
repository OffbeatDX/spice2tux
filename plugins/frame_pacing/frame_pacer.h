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
    static constexpr int calm_frames = 64;          // Regular frames in a row before waiting.
    static constexpr int min_hold = 512;            // After an early frame, about 4 seconds at 120 Hz.
    static constexpr int max_hold = 512 * 512;      // Over half an hour.

    struct Stats {
        std::uint64_t frames = 0;
        std::uint64_t waited = 0;
        std::uint64_t missed = 0;                   // Late frames that had waited.
        ns wait_total = 0;
    };

    // The game leaves out its sleep once a frame has taken all but the last millisecond, counted from when Present
    // returned. Could such a frame be over?
    bool slow_frame_over(ns now) const {
        return period_ && now - start_ > period_ - ms * 3 / 2;
    }

    // A frame starts: Present has returned and the controls haven't been read yet.
    // Returns the time to wait until, or 0 to let the game do its own sleep.
    ns frame_start(ns now) {
        const ns interval = now - start_;
        const bool first = start_ == 0;
        const bool long_work = !slept_;  // Too slow for the game to want any sleep.
        const bool had_waited = waiting_;
        start_ = work_start_ = now;
        slept_ = waiting_ = false;
        ++stats_.frames;
        if (first || !period_) {
            calm_ = 0;
            return 0;
        }

        // Frames that are too slow even without a wait, such as on loading screens, say nothing about the next ones.
        const bool loading = interval > period_ * 5 / 2 || (long_work && !had_waited);
        if (!loading) {
            // The game only leaves out its sleep in the last millisecond, so then assume it took all there was.
            add_work(long_work ? period_ - waited_ : work_);
            if (had_waited && interval > period_ * 3 / 2) {
                ++stats_.missed;
                margin_ = std::min(margin_ + missed_step, max_margin);
            }
        }
        const ns error = interval - period_;
        // Present came back early. If the screen is faster than the game, only the game's own sleep keeps the pace.
        // It can also be a hiccup, so try again later, but less and less often.
        if (had_waited && interval > 0 && error < -period_ / 8) {
            hold_ = next_hold_;
            next_hold_ = std::min(next_hold_ * 8, max_hold);
        }
        hold_ = std::max(hold_ - 1, 0);
        if (long_work || error > period_ / 8 || error < -period_ / 8) {
            calm_ = 0;
            return 0;
        }

        // Present returns when the screen takes the picture, or a bit later. So follow early returns at once,
        // and late ones slowly.
        if (calm_++ == 0) {
            due_ = now;
            average_ = interval;
        } else {
            average_ += (interval - average_) / 32;
            due_ += average_;  // Not exactly the game's rate, 59.94 Hz for example.
            due_ = now < due_ ? now : due_ + (now - due_) / 16;
        }
        margin_ = std::max(margin_ - margin_relax, base_margin);
        const ns drift = average_ - period_;
        if (hold_ || calm_ < calm_frames || drift > period_ / 64 || drift < -period_ / 64) {
            return 0;
        }

        const ns needed = std::max(slowest() + work_headroom, min_work) + margin_;
        room_ = std::max(needed, room_ - room_relax);
        const ns until = due_ + average_ - room_;
        if (until - now < min_wait) {
            return 0;
        }
        waiting_ = true;
        return until;
    }

    // The wait that frame_start asked for is over.
    void wait_done(ns now) {
        waited_ = now - start_;
        work_start_ = now;
        ++stats_.waited;
        stats_.wait_total += waited_;
    }

    // The game wants to sleep before it calls Present. Returns true if this frame has already waited instead.
    bool before_present(ns now, unsigned sleep_ms) {
        work_ = now - work_start_;
        slept_ = true;
        // It asks for 1000 / fps - time since the last Present - 1, rounded down. That gives away its frame rate.
        const ns asked = now - start_ + sleep_ms * ms + ms * 3 / 2;
        ns period = 0;
        for (const ns known : {ns(1'000'000'000 / 120), ns(1'000'000'000 / 60)}) {
            if (asked > known - ms && asked < known + ms) {
                period = known;
            }
        }
        if (period != period_) {
            period_ = period;
            calm_ = 0;
        }
        return waiting_;
    }

    const Stats &stats() const { return stats_; }

private:
    static constexpr int blocks = 8;
    static constexpr int block_frames = 64;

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
    bool waiting_ = false;
    Stats stats_;
};
