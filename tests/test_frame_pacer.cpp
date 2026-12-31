#include <algorithm>
#include <cassert>
#include <cmath>
#include <cstdint>
#include <functional>

#include "frame_pacer.h"

using ns = FramePacer::ns;

namespace {
    constexpr double ms = 1e6;

    // Repeatable noise between 0 and 1.
    double noise(int i) {
        const std::uint32_t x = (static_cast<std::uint32_t>(i) + 1) * 2654435761u;
        return static_cast<double>((x ^ (x >> 15)) % 1000) / 1000;
    }

    // The game, its screen and Wine's timers. Present returns when the screen takes the picture.
    struct Game {
        double period = 1e9 / 120;
        double fps = 120;
        bool vsync = true;
        bool vrr = false;           // The screen refreshes when a picture is ready, but not faster than `period`.
        double returned = 1e9;      // When Present last returned.
        double take_time = 0.3 * ms;  // How long before that the picture has to be there.
        double jitter = 0;          // How much later than the refresh Present can return.
        double hiccup = 0;          // The same, but only once.
        bool sleeps = true;         // LDJ does, M39 and KFC leave all the waiting to Present.
        FramePacer pacer;
        int waited = 0, late = 0, count = 0;
        double wait = 0;            // Of the last frame.
        double wait_total = 0;

        // `work` is how long the frame takes.
        void frame(double work, double noise = 0) {
            const double back = returned + jitter * ::noise(count++) + hiccup;
            hiccup = 0;
            const double start = back + noise;
            const ns until = sleeps ? pacer.frame_start(static_cast<ns>(start))
                : pacer.frame_start(static_cast<ns>(start), static_cast<ns>(back));
            double poll = start;
            wait = 0;
            if (until) {
                assert(until > start);
                poll = static_cast<double>(until) + 0.02 * ms;
                pacer.wait_done(static_cast<ns>(poll));
                wait = poll - start;
                wait_total += wait;
                ++waited;
            }
            double present = poll + work;
            const double rest = 1000 / fps - (present - back) / ms - 1;
            if (!sleeps) {
                pacer.before_present(static_cast<ns>(present));
            } else if (rest > 0 && !pacer.before_present(static_cast<ns>(present), static_cast<unsigned>(rest))) {
                present += std::floor(rest) * ms + 0.06 * ms;
            }
            double next = returned + period;
            if (!vsync) {
                next = present + 0.05 * ms;
            }
            if (vrr) {
                next = std::max(next, present + take_time);
            }
            while (next < present + (vsync ? take_time : 0)) {
                next += period;
                ++late;
            }
            returned = next;
        }

        void frames(int count, const std::function<double(int)> &work) {
            for (int i = 0; i < count; ++i) {
                frame(work(i));
            }
        }
    };

    double steady(int) { return 1.3 * ms; }

    void steady_frames() {
        for (const double fps : { 120.0, 60.0 }) {
            for (const double real : { 1.0, 0.9999, 1.001 }) {  // 119.99 and 59.94 Hz screens.
                Game game;
                game.fps = fps;
                game.period = 1e9 / fps * real;
                game.frames(40, steady);
                assert(!game.waited);  // Not before it knows the frames are regular.
                game.frames(1000, steady);
                assert(game.waited > 950 && !game.late);
                assert(std::abs(game.wait - (game.period - 4.2 * ms)) < 0.1 * ms);
            }
        }
    }

    // As measured in songs: usually 1.3 ms, now and then almost 3.
    void noisy_work() {
        Game game;
        const auto work = [](int i) { return (1.0 + 0.7 * noise(i) + (i % 97 == 0 ? 1.2 : 0)) * ms; };
        game.frames(200, work);
        double shortest = 1e9, longest = 0;
        for (int i = 0; i < 12000; ++i) {
            game.frame(work(i), 0.1 * ms * noise(i * 7));
            assert(game.wait);
            shortest = std::min(shortest, game.wait);
            longest = std::max(longest, game.wait);
        }
        assert(!game.late);
        assert(shortest > 3.8 * ms && longest - shortest < 0.3 * ms);  // The same for the whole song.
    }

    void heavier_scene() {
        Game game;
        game.frames(500, steady);
        const double before = game.wait;
        game.frames(300, [](int i) { return (1.5 + i * 0.01) * ms; });  // Up to 4.5 ms.
        assert(game.wait && game.wait < before - 1.2 * ms);
        assert(!game.late);
        // Too heavy to gain anything: the game sleeps on its own.
        game.frames(200, [](int i) { return (4.5 + i * 0.01) * ms; });
        assert(!game.wait && !game.late);
        // The wait comes back gradually.
        double last = 1 * ms, step = 0;
        for (int i = 0; i < 2000; ++i) {
            game.frame(1.3 * ms);
            if (game.wait) {
                step = std::max(step, game.wait - last);
                last = game.wait;
            }
        }
        assert(std::abs(game.wait - before) < 0.1 * ms && step < 0.05 * ms);
    }

    void spike() {
        Game game;
        game.frames(1000, steady);
        const double before = game.wait;
        game.frame(5 * ms);  // 5 ms would have been fine without the wait.
        assert(game.late == 1);
        game.frame(1.3 * ms);
        assert(!game.wait && game.pacer.stats().missed == 1);
        game.frames(50, steady);
        assert(!game.wait);
        game.frames(100, steady);
        const double careful = game.wait;
        assert(careful < before - 1.5 * ms);
        game.frame(5 * ms);  // The same again isn't late.
        assert(game.late == 1);
        // Some of the caution stays for a minute.
        game.frames(1500, steady);
        assert(game.wait < before - 0.3 * ms && game.wait > careful);
        game.frames(8000, steady);
        assert(std::abs(game.wait - before) < 0.1 * ms);
    }

    // Uses up its sleep but is still on time.
    void slow_frame() {
        Game game;
        game.frames(1000, steady);
        game.frame(3.8 * ms);
        assert(!game.late);
        game.frame(1.3 * ms);
        assert(!game.wait && !game.pacer.stats().missed);
    }

    void scene_load() {
        Game game;
        game.frames(1000, steady);
        const double before = game.wait;
        for (int i = 0; i < 20; ++i) {
            game.frame((30 + 500 * noise(i)) * ms);
            assert(i == 0 || !game.wait);
        }
        const int late = game.late;
        game.frames(60, steady);
        assert(!game.wait);
        assert(!game.pacer.stats().missed);  // Not the wait's fault.
        game.frames(10, steady);  // A song can start right after.
        assert(game.late == late && std::abs(game.wait - before) < 0.1 * ms);
    }

    // The screen skips a refresh by itself, such as when the desktop is busy.
    void missed_refresh() {
        Game game;
        game.frames(1000, steady);
        const double before = game.wait;
        game.returned += game.period;
        game.frame(1.3 * ms);
        assert(!game.wait);
        game.frames(200, steady);
        assert(game.wait && game.wait < before);
        assert(!game.late);
    }

    // The desktop starts to take pictures at another time.
    void moved_deadline() {
        for (const double moved : { -1.0, 1.0 }) {
            Game game;
            game.take_time = 0.6 * ms;
            const auto work = [](int i) { return (2.4 + 0.5 * noise(i)) * ms; };
            game.frames(1000, work);
            const double before = game.wait;
            game.returned += moved * ms;
            game.frames(500, work);
            assert(std::abs(game.wait - before) < 0.1 * ms && !game.late);
        }
    }

    // Without vsync the game's own sleep sets the pace, a bit fast. Leave it alone.
    void no_vsync() {
        for (const double work : { 0.4, 1.2, 1.3, 1.9 }) {
            Game game;
            game.vsync = false;
            game.frames(3000, [&](int i) { return (work + 0.1 * noise(i)) * ms; });
            assert(!game.waited);
        }
    }

    void wrong_rate() {
        for (const double hz : { 165.0, 144.0, 130.0, 110.0, 100.0, 75.0, 60.0 }) {
            Game game;
            game.period = 1e9 / hz;
            game.frames(3000, steady);
            assert(!game.waited);
        }
        for (const double fps : { 75.0, 90.0, 100.0, 144.0, 165.0 }) {  // Unusual rates that the game does ask for.
            for (const double hz : { fps, 120.0 }) {
                Game game;
                game.fps = fps;
                game.period = 1e9 / hz;
                game.frames(3000, [](int i) { return (0.5 + 2 * noise(i)) * ms; });
                assert(!game.waited);
            }
        }
    }

    void changed_rate() {
        Game game;
        game.frames(500, steady);
        assert(game.wait);
        game.fps = 60;
        game.period = 1e9 / 60;
        game.frames(3, steady);
        assert(!game.wait);
        game.frames(500, steady);
        assert(game.wait > 12 * ms && !game.late);
        // And back. Two frames at 120 Hz can look like one at 60 Hz if the first one leaves out its sleep.
        for (const int frames : { 2, 500 }) {
            Game other;
            other.fps = 60;
            other.period = 1e9 / 60;
            other.frames(frames, steady);
            other.fps = 120;
            other.period = 1e9 / 120;
            other.frames(1, steady);  // This one can still wait for the old rate.
            other.late = 0;
            other.frames(1500, steady);
            assert(other.wait > 3.8 * ms && !other.late);
        }
    }

    void clock_jumps() {
        for (const double jump : { -5e9, -3 * ms, 3 * ms, 3600e9 }) {
            Game game;
            game.returned = 100e9;
            game.frames(500, steady);
            game.returned += jump;
            game.frame(1.3 * ms);
            assert(!game.wait);
            game.frames(1500, steady);
            assert(game.wait > 3.6 * ms && !game.late);
        }
    }

    // The game's own sleep skips the refreshes in between here. Without it, a short frame could come too early.
    void fast_screen() {
        for (const double fps : { 120.0, 60.0 }) {
            for (const int times : { 2, 3, 4 }) {
                Game game;
                game.fps = fps;
                game.period = 1e9 / fps / times;
                const double frame = 1e9 / fps;
                int early = 0;
                for (int i = 0; i < 200000; ++i) {  // Almost half an hour at 120 FPS, with a heavier moment now and then.
                    const double before = game.returned;
                    game.frame(i % 5000 < 20 ? frame * 0.54 : 1.3 * ms, (i % 700 == 0 ? 0.7 : 0.1) * ms * noise(i));
                    early += game.returned - before < frame * 0.9;
                }
                assert(early <= 4);
            }
        }
    }

    // Present doesn't wait for the screen for a moment, such as when switching to another window.
    void early_frame() {
        Game game;
        game.frames(1000, steady);
        const double before = game.wait;
        game.vsync = false;
        game.frame(1.3 * ms);
        game.vsync = true;
        game.frames(500, steady);
        assert(!game.wait);
        game.frames(500, steady);
        assert(std::abs(game.wait - before) < 0.1 * ms && !game.late);
    }

    // Something holds up the game between Present and the start of a frame. The picture is still on time then, so
    // there's no reason to stop, and it isn't another frame rate either.
    void late_start() {
        for (const double fps : { 120.0, 60.0 }) {
            for (const double gap : { 0.4, 0.6, 0.9, 1.1, 1.6, 2.3 }) {
                for (const double work : { 0.1, 0.2, 0.4, 1.3 }) {
                    Game game;
                    game.fps = fps;
                    game.period = 1e9 / fps;
                    game.frames(1000, [&](int) { return work * ms; });
                    const double before = game.wait;
                    const int waited = game.waited;
                    for (int i = 0; i < 3000; ++i) {
                        game.frame(work * ms, i % 100 == 50 ? gap * ms : 0.03 * ms);
                    }
                    assert(game.waited == waited + 3000 && !game.late && !game.pacer.pauses());
                    assert(std::abs(game.wait - before) < 0.1 * ms);
                }
            }
        }
    }

    // The same for every frame for a while, such as when the PC is busy.
    void late_starts() {
        for (const double fps : { 120.0, 60.0 }) {
            for (const int length : { 5, 13, 5000 }) {
                for (double gap = 0.4; gap < 2.7; gap += 0.1) {
                    for (double work = 0.3; work < 2.8; work += 0.1) {
                        Game game;
                        game.fps = fps;
                        game.period = 1e9 / fps;
                        const auto frames = [&](int count, double late) {
                            for (int i = 0; i < count; ++i) {
                                game.frame((work + 0.1 * noise(i)) * ms, (late + 0.05 * noise(i * 7)) * ms);
                            }
                        };
                        frames(1000, 0);
                        const double before = game.wait;
                        const int waited = game.waited;
                        frames(length, gap);
                        if (length < 100) {
                            frames(100, 0);
                            assert(game.waited == waited + length + 100);
                        } else {
                            frames(1000, 0);  // If it paused, that's over too.
                        }
                        assert(!game.late && !game.pacer.pause_count(FramePacer::Cause::early));
                        assert(std::abs(game.wait - before) < 0.15 * ms);
                    }
                }
            }
        }
    }

    // A slow PC always takes a moment between Present and the start of a frame.
    void slow_pc() {
        for (const double fps : { 120.0, 60.0 }) {
            for (const double real : { 1.0, 0.9999, 1.001 }) {
                for (const double gap : { 0.1, 0.3, 0.5, 0.7 }) {
                    Game game;
                    game.fps = fps;
                    game.period = 1e9 / fps * real;
                    for (int i = 0; i < 5000; ++i) {
                        game.frame((1.8 + 0.7 * noise(i)) * ms, (gap + 0.1 * noise(i * 7)) * ms);
                    }
                    assert(game.waited > 4900 && !game.late && !game.pacer.pauses());
                    // Its work can always be the same in the end, which shows less about when Present returned.
                    for (double work = 0.3; work < 2.3; work += 0.05) {
                        game.frame(100 * ms);
                        game.late = 0;
                        const int waited = game.waited;
                        for (int i = 0; i < 200; ++i) {
                            game.frame((work + 0.05 * noise(i)) * ms, (gap + 0.05 * noise(i * 7)) * ms);
                        }
                        assert(game.waited > waited + 120 && !game.late);
                    }
                }
            }
        }
    }

    // Present doesn't always return right when the screen refreshes. With more than this, the game's own sleep makes
    // frames late.
    void jitter() {
        for (const double fps : { 120.0, 60.0 }) {
            for (const double jitter : { 0.2, 0.5, 0.7 }) {
                Game game;
                game.fps = fps;
                game.period = 1e9 / fps;
                game.jitter = jitter * ms;
                game.frames(20000, steady);
                assert(game.waited > 19900 && !game.pacer.stats().missed && !game.pacer.pauses());
            }
        }
    }

    // Present returns late now and then, although the picture was on time.
    void late_returns() {
        for (const double fps : { 120.0, 60.0 }) {
            for (const int row : { 1, 2, 3 }) {
                for (double late = 0.4; late < 2.6; late += 0.1) {
                    Game game;
                    game.fps = fps;
                    game.period = 1e9 / fps;
                    const auto work = [](int i) { return (1.8 + noise(i)) * ms; };
                    game.frames(1000, work);
                    const double before = game.wait;
                    const int waited = game.waited;
                    for (int i = 0; i < 20; ++i) {
                        for (int j = 0; j < row; ++j) {
                            game.hiccup = late * ms;
                            game.frame(work(i * 3 + j));
                        }
                        game.frames(150, work);
                    }
                    assert(!game.late && game.waited == waited + 20 * (150 + row));
                    assert(std::abs(game.wait - before) < 0.1 * ms);
                }
            }
        }
    }

    // A late start and then so much work that the game leaves out its sleep. The next frame still counts.
    void late_and_slow() {
        for (const double gap : { 1.6, 2.0, 2.6 }) {
            Game game;
            game.frames(1000, steady);
            game.frame(3.5 * ms, gap * ms);
            assert(!game.late);
            assert(game.pacer.slow_frame_over(static_cast<ns>(game.returned)));
        }
    }

    // A screen with a variable rate. At its highest rate it's like any other. A faster one follows the game's own
    // sleep, so that has to stay.
    void variable_rate() {
        for (const double fps : { 120.0, 60.0 }) {
            for (const double hz : { fps, 144.0, 165.0, 240.0 }) {
                for (const double work : { 0.3, 1.3, 2.4 }) {
                    Game game;
                    game.fps = fps;
                    game.period = 1e9 / hz;
                    game.vrr = true;
                    const double start = game.returned;
                    game.frames(20000, [&](int i) { return (work + 0.2 * noise(i)) * ms; });
                    const double average = (game.returned - start) / 20000;
                    if (hz == fps) {
                        assert(game.waited > 19000 && std::abs(average - game.period) < 0.01 * ms);
                    } else {
                        assert(!game.waited);
                    }
                }
            }
        }
    }

    void pauses() {
        using Cause = FramePacer::Cause;
        Game game;
        game.frames(500, steady);
        game.frame(100 * ms);
        game.frames(500, steady);
        assert(game.pacer.pauses() == 1 && game.pacer.pause_count(Cause::loading) == 1);
        assert(game.pacer.pause(0).interval > 99 * ms && game.pacer.pause(0).work > 99 * ms);
        game.returned += game.period;
        const double at = game.returned;
        game.frames(500, steady);
        assert(game.pacer.pauses() == 2 && game.pacer.pause_count(Cause::late) == 1);
        const FramePacer::Pause &pause = game.pacer.pause(1);
        assert(pause.cause == Cause::late && pause.start == static_cast<ns>(at));
        assert(std::abs(static_cast<double>(pause.interval) - 2 * game.period) < 0.01 * ms);
        assert(pause.frames >= FramePacer::calm_frames && pause.frames < 2 * FramePacer::calm_frames);
        Game slow;
        slow.frames(500, steady);
        slow.frame(5 * ms);
        slow.frame(1.3 * ms);
        assert(slow.pacer.pause(0).cause == Cause::slow && slow.pacer.pause(0).work > 5 * ms);
        for (int i = 0; i < 300; ++i) {
            game.returned += game.period;
            game.frames(1000, steady);
        }
        assert(game.pacer.pauses() == FramePacer::max_pauses && game.pacer.pause_count(Cause::late) == 301);
        for (unsigned i = 1; i < game.pacer.pauses(); ++i) {
            assert(game.pacer.pause(i).start > game.pacer.pause(i - 1).start);
        }
    }

    // Other calls from the same place must not look like a new frame, however long the wait was.
    void slow_frames_end() {
        for (const double fps : { 120.0, 60.0 }) {
            Game game;
            game.fps = fps;
            game.period = 1e9 / fps;
            assert(!game.pacer.slow_frame_over(static_cast<ns>(game.returned)));
            game.frames(500, steady);
            const double start = game.returned;
            game.frame(1.3 * ms);
            assert(game.wait);
            assert(!game.pacer.slow_frame_over(static_cast<ns>(start + game.wait + 1.3 * ms)));
            assert(game.pacer.slow_frame_over(static_cast<ns>(start + game.period - 0.9 * ms)));
        }
    }

    Game sleepless(int fps) {
        Game game;
        game.sleeps = false;
        game.fps = fps;
        game.period = 1e9 / fps;
        game.pacer = FramePacer(fps);
        return game;
    }

    // A game that doesn't sleep before Present, such as M39 or KFC.
    void no_sleep() {
        for (const int fps : { 120, 60 }) {
            for (const double real : { 1.0, 0.9999, 1.001 }) {
                Game game = sleepless(fps);
                game.period *= real;
                game.frames(40, steady);
                assert(!game.waited);
                game.frames(1000, steady);
                assert(game.waited > 950 && !game.late);
                assert(std::abs(game.wait - (game.period - 4.2 * ms)) < 0.1 * ms);
                const double before = game.wait;

                // Heavier and lighter again, with time taken between Present and the start of a frame.
                for (int i = 0; i < 20000; ++i) {
                    game.frame((1.0 + 0.7 * noise(i) + (i % 97 == 0 ? 1.2 : 0)) * ms, 0.5 * ms * noise(i * 7));
                    assert(game.wait > 0);
                }
                assert(!game.late && !game.pacer.pauses());

                // Too heavy to gain anything, and then loading.
                game.frames(1000, [&](int i) { return 2.8 * ms + (game.period - 3.8 * ms) * i / 1000; });
                assert(!game.wait && !game.late);
                game.frames(5, [](int) { return 200 * ms; });
                game.late = 0;
                game.frames(3000, steady);
                assert(std::abs(game.wait - before) < 0.3 * ms && !game.late);

                // Present returns late now and then, or later from now on.
                for (int i = 0; i < 20; ++i) {
                    game.hiccup = 2 * ms;
                    game.frames(150, steady);
                }
                assert(!game.late);
                game.returned += 1 * ms;
                game.frames(500, steady);
                assert(std::abs(game.wait - before) < 0.3 * ms && !game.late);
            }
        }
        // Missing one refresh makes it careful, not slow.
        Game game = sleepless(120);
        game.frames(1000, steady);
        game.frame(5 * ms);
        game.frame(1.3 * ms);
        assert(game.late == 1 && !game.wait);
        game.frames(1000, steady);
        assert(game.wait && game.late == 1);

        // A heavier frame that's still on time doesn't stop it. The next ones only wait less.
        Game heavy = sleepless(120);
        heavy.frames(1000, steady);
        const int before_heavy = heavy.waited;
        heavy.frame(3.6 * ms);
        heavy.frames(100, steady);
        assert(!heavy.late && !heavy.pacer.pauses() && heavy.waited == before_heavy + 101);

        // One that only just fits without a wait is late once, and then it leaves enough room.
        for (const double work : { 7.4, 7.7 }) {
            Game close = sleepless(120);
            close.frames(1000, steady);
            for (int i = 0; i < 20; ++i) {
                close.frame(work * ms);
                close.frames(300, steady);
            }
            assert(close.late == 1 && close.pacer.stats().missed == 1);
            close.frames(1000, steady);
            assert(close.wait > 3 * ms);
        }

        // On time after a short wait, so the next frames only have no room to wait.
        Game tight = sleepless(120);
        tight.frames(1000, [](int i) { return (i < 500 ? 5.7 : 6.3) * ms; });
        assert(tight.wait > 0.4 * ms && tight.wait < 0.9 * ms);
        tight.frame(7.35 * ms);
        tight.frame(1.3 * ms);
        assert(!tight.late && tight.pacer.pauses() == 1);
        assert(tight.pacer.pause(0).cause == FramePacer::Cause::no_room);

        // It remembers how long the frame really took, so the same again soon after isn't late.
        Game spikes = sleepless(120);
        spikes.frames(1000, steady);
        spikes.frame(6.5 * ms);
        assert(spikes.late == 1);
        spikes.frames(200, steady);
        spikes.frame(6.5 * ms);
        assert(spikes.late == 1);
        assert(spikes.pacer.pause(0).work > 6.4 * ms && spikes.pacer.pause(0).work < 6.6 * ms);

        // Menus can hitch in frames that no wait could have made late or on time. That doesn't cost anything later.
        for (const double hitch : { 8.2, 11.0, 18.0, 30.0 }) {
            Game menus = sleepless(120);
            menus.frames(1000, steady);
            const double usual = menus.wait;
            for (int i = 0; i < 20; ++i) {
                menus.frame(hitch * ms);
                menus.frames(100, steady);
                assert(std::abs(menus.wait - usual) < 0.1 * ms);
            }
            assert(!menus.pacer.stats().missed);
            assert(menus.pacer.pause_count(FramePacer::Cause::loading) == 20);
        }

        // The second screen's picture takes a while on every other frame. That isn't part of the frame's work.
        for (const double gap : { 0.5, 2.0, 3.5, 4.5, 6.0 }) {
            Game two = sleepless(120);
            for (int i = 0; i < 5000; ++i) {
                two.frame(1.3 * ms, i % 2 ? gap * ms : 0);
            }
            assert(two.waited > (gap < 3 ? 4900 : 2400) && !two.late);
            // Nor is it part of the wait that ends up in the log.
            assert(std::abs(static_cast<double>(two.pacer.stats().wait_total) - two.wait_total) < 0.01 * ms);
        }

        // Present returns late for a while, as when the PC is busy, and then on time again. That looks like an early frame,
        // but it only takes a moment to get going again, however often it happens.
        for (const double delay : { 2.0, 2.5 }) {
            Game shaky = sleepless(120);
            shaky.frames(1000, steady);
            const double usual = shaky.wait;
            for (int i = 0; i < 20; ++i) {
                for (int j = 0; j < 40; ++j) {
                    shaky.hiccup = delay * ms;
                    shaky.frame(1.3 * ms);
                }
                shaky.frames(100, steady);
                assert(std::abs(shaky.wait - usual) < 0.3 * ms);
            }
            assert(shaky.pacer.pause_count(FramePacer::Cause::early) == 20 && !shaky.late);
        }

        // Anything at all, on a screen with a fixed or variable rate.
        for (const int fps : { 120, 60 }) {
            for (const bool vrr : { false, true }) {
                Game any = sleepless(fps);
                any.vrr = vrr;
                any.frames(3000, steady);
                assert(any.waited > 2900 && !any.late);
                for (int i = 0; i < 50000; ++i) {
                    const double r = noise(i), s = noise(i * 31 + 5);
                    any.frame((s > 0.999 ? 300 * r : s > 0.98 ? 8 * r : 1 + 2 * r) * ms, 0.2 * ms * noise(i * 3));
                    assert(any.wait < any.period - 4 * ms);
                }
            }
        }
    }

    // It must never make such a game slower or faster than it would be on its own.
    void no_sleep_at_another_rate() {
        for (const double hz : { 240.0, 165.0, 144.0, 100.0, 60.0 }) {
            Game game = sleepless(120);
            game.period = 1e9 / hz;
            game.frames(3000, steady);
            assert(!game.waited);
        }
        for (const int fps : { 120, 60 }) {
            for (const double work : { 0.4, 1.3, 6.0 }) {
                Game game = sleepless(fps);
                game.vsync = false;
                game.frames(3000, [&](int i) { return (work + 0.1 * noise(i)) * ms; });
                assert(!game.waited);
            }
        }
        Game faster = sleepless(60);
        faster.period = 1e9 / 120;
        faster.frames(3000, steady);
        assert(!faster.waited);
        Game unknown = sleepless(120);
        unknown.pacer = FramePacer(0);
        unknown.frames(3000, steady);
        assert(!unknown.waited);
    }

    // It must never ask to wait past the time the game would have presented at.
    void never_too_long() {
        Game game;
        for (int i = 0; i < 50000; ++i) {
            const double r = noise(i), s = noise(i * 31 + 5);
            game.frame((s > 0.999 ? 300 * r : s > 0.98 ? 8 * r : 1 + 2 * r) * ms, 0.2 * ms * noise(i * 3));
            assert(game.wait < game.period - 4 * ms);
        }
    }
}

int main() {
    steady_frames();
    noisy_work();
    heavier_scene();
    spike();
    slow_frame();
    scene_load();
    missed_refresh();
    moved_deadline();
    no_vsync();
    wrong_rate();
    changed_rate();
    clock_jumps();
    fast_screen();
    early_frame();
    late_start();
    late_starts();
    slow_pc();
    jitter();
    late_returns();
    late_and_slow();
    variable_rate();
    pauses();
    slow_frames_end();
    no_sleep();
    no_sleep_at_another_rate();
    never_too_long();
}
