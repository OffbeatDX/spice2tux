#include <cassert>
#include <cmath>
#include <cstdint>
#include <functional>

#include "frame_pacer.h"

using ns = FramePacer::ns;

namespace {
    constexpr double ms = 1e6;

    // The game, its screen and Wine's timers. Present returns when the screen takes the picture.
    struct Game {
        double period = 1e9 / 120;
        double fps = 120;
        bool vsync = true;
        double returned = 1e9;      // When Present last returned.
        double take_time = 0.3 * ms;  // How long before that the picture has to be there.
        FramePacer pacer;
        int waited = 0, late = 0;
        double wait = 0;            // Of the last frame.

        // `work` is how long the frame takes.
        void frame(double work, double noise = 0) {
            const double start = returned + noise;
            const ns until = pacer.frame_start(static_cast<ns>(start));
            double poll = start;
            wait = 0;
            if (until) {
                assert(until > start);
                poll = static_cast<double>(until) + 0.02 * ms;
                pacer.wait_done(static_cast<ns>(poll));
                wait = poll - start;
                ++waited;
            }
            double present = poll + work;
            const double rest = 1000 / fps - (present - returned) / ms - 1;
            if (rest > 0 && !pacer.before_present(static_cast<ns>(present), static_cast<unsigned>(rest))) {
                present += std::floor(rest) * ms + 0.06 * ms;
            }
            double next = returned + period;
            if (!vsync) {
                next = present + 0.05 * ms;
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

    // Repeatable noise between 0 and 1.
    double noise(int i) {
        const std::uint32_t x = (static_cast<std::uint32_t>(i) + 1) * 2654435761u;
        return static_cast<double>((x ^ (x >> 15)) % 1000) / 1000;
    }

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
        double last = 0.5 * ms, step = 0;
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
            const auto work = [](int) { return 2.9 * ms; };
            game.frames(1000, work);
            game.returned += moved * ms;
            game.frames(500, work);
            assert(game.wait > 3.8 * ms && !game.late);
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
        for (const double hz : { 165.0, 144.0, 100.0, 75.0, 60.0 }) {
            Game game;
            game.period = 1e9 / hz;
            game.frames(3000, steady);
            assert(!game.waited);
        }
        Game game;  // An unusual rate that the game does ask for.
        game.fps = 90;
        game.period = 1e9 / 90;
        game.frames(3000, steady);
        assert(!game.waited);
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
    slow_frames_end();
    never_too_long();
}
