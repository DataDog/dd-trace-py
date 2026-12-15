#pragma once

// Python-free core of the native GC pause tracker: a start time per generation, two windows
// that drain() swaps (a double buffer), and two try-locks. _gc_pause.cpp feeds it from a
// gc.callbacks entry with real clocks and thread IDs, and stack/test/test_gc_pause_core.cpp
// drives it with fake ones.

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <optional>
#include <thread>
#include <type_traits>

namespace Datadog::gc_pause {

// CPython reports generations 0 to 2.
inline constexpr std::size_t generation_count = 3;

// Events per window. Pauses past the cap go to the totals.
inline constexpr std::size_t max_events = 1024;
// Short young collections can fill a window early, so the last slots only take long pauses:
// a full collection late in the window still gets an event.
inline constexpr std::size_t long_pause_reserved_events = 64;
inline constexpr std::size_t short_pause_event_limit = max_events - long_pause_reserved_events;
inline constexpr std::int64_t long_pause_ns = 10'000'000;

// The threshold that keeps no events: no pause is this long.
inline constexpr std::int64_t no_events = std::numeric_limits<std::int64_t>::max();

// What an event records besides its generation and pause. Read only for pauses that become
// events.
struct EventContext
{
    std::int64_t end_monotonic_ns = 0;
    std::uint64_t thread_id = 0;
    std::uint64_t native_thread_id = 0;
};

struct Event
{
    std::size_t generation = 0;
    std::int64_t pause_ns = 0;
    EventContext context;
};

struct Window
{
    // Pauses below the threshold, plus pauses that missed the event cap. Events are not in
    // these totals.
    std::array<std::uint64_t, generation_count> pause_count{};
    std::array<std::int64_t, generation_count> pause_total_ns{};
    // Pauses at or above the threshold that missed the event cap. They are also in the totals.
    std::uint64_t dropped_pauses = 0;
    std::int64_t dropped_pause_ns = 0;
    std::size_t event_count = 0;
    std::array<Event, max_events> events{};

    void clear() noexcept
    {
        pause_count = {};
        pause_total_ns = {};
        dropped_pauses = 0;
        dropped_pause_ns = 0;
        event_count = 0;
    }
};

// A lock that the GC callback only tries, so a collection never waits for it: CPython can
// start a collection on a thread that already holds it. Resetting it in a fork child is a
// plain store, with no pthread mutex to recreate.
class TryLock
{
  public:
    bool try_lock() noexcept { return !locked_.exchange(true, std::memory_order_acquire); }

    // For callers that may wait a little. A holder runs a few hundred nanoseconds of native
    // code, unless it was a thread that a fork did not copy, so this gives up after a bounded
    // number of yields instead of hanging.
    bool lock_with_spin() noexcept
    {
        for (int attempt = 0; attempt < max_spin_attempts; ++attempt) {
            if (!locked_.load(std::memory_order_relaxed) && try_lock()) {
                return true;
            }
            std::this_thread::yield();
        }
        return false;
    }

    void unlock() noexcept { locked_.store(false, std::memory_order_release); }

    // Only in a fork child, where no thread holds it.
    void reset() noexcept { locked_.store(false, std::memory_order_relaxed); }

    bool is_locked() const noexcept { return locked_.load(std::memory_order_relaxed); }

  private:
    static constexpr int max_spin_attempts = 1000;
    std::atomic<bool> locked_{ false };
};

class Tracker
{
  public:
    struct State
    {
        bool installed = false;
        std::int64_t threshold_ns = no_events;
        std::size_t starts_in_flight = 0;
        std::array<std::uint64_t, generation_count> pause_count{};
        std::array<std::int64_t, generation_count> pause_total_ns{};
        std::size_t event_count = 0;
        std::uint64_t dropped_pauses = 0;
        std::int64_t dropped_pause_ns = 0;
        std::uint64_t skipped = 0;
        bool drain_busy = false;
    };

    // Owns the window it swapped out of the callback's way. On destruction it clears that
    // window and lets the next drain run. acquired() is false while another Drain owns one,
    // or when the buffer lock stayed busy; the data then waits for the next drain.
    class Drain
    {
      public:
        explicit Drain(Tracker& tracker) noexcept
          : tracker_(tracker)
        {
            if (!tracker_.drain_lock_.try_lock()) {
                return;
            }
            if (!tracker_.buffer_lock_.lock_with_spin()) {
                tracker_.drain_lock_.unlock();
                return;
            }
            // Remember the fork/reset generation so a destructor that outlives
            // reset_after_fork() does not clear a later drain's window or unlock its lock.
            reset_epoch_ = tracker_.reset_epoch_.load(std::memory_order_relaxed);
            window_ = &tracker_.windows_[tracker_.active_];
            tracker_.active_ ^= 1;
            skipped_ = tracker_.skipped_.exchange(0, std::memory_order_relaxed);
            tracker_.buffer_lock_.unlock();
        }

        ~Drain()
        {
            if (window_ == nullptr) {
                return;
            }
            if (reset_epoch_ != tracker_.reset_epoch_.load(std::memory_order_relaxed)) {
                return;
            }
            window_->clear();
            tracker_.drain_lock_.unlock();
        }

        Drain(const Drain&) = delete;
        Drain& operator=(const Drain&) = delete;
        Drain(Drain&&) = delete;
        Drain& operator=(Drain&&) = delete;

        bool acquired() const noexcept { return window_ != nullptr; }
        const Window& window() const noexcept { return *window_; }
        // Stops lost since the previous drain, to lock contention or without a start.
        std::uint64_t skipped() const noexcept { return skipped_; }

      private:
        Tracker& tracker_;
        Window* window_ = nullptr;
        std::uint64_t skipped_ = 0;
        std::uint64_t reset_epoch_ = 0;
    };

    // The callback's start phase. pause_clock is read only when the start is kept.
    template<typename PauseClock>
    void on_start(long generation, PauseClock&& pause_clock) noexcept
    {
        static_assert(std::is_nothrow_invocable_r_v<std::int64_t, PauseClock&>);
        if (!is_generation(generation) || !installed_.load(std::memory_order_acquire)) {
            return;
        }
        const auto gen = static_cast<std::size_t>(generation);
        // Session before start_ns so a stop that sees the start also sees its session.
        start_session_[gen].store(session_epoch_.load(std::memory_order_acquire), std::memory_order_relaxed);
        start_ns_[gen].store(pause_clock(), std::memory_order_relaxed);
    }

    // The callback's stop phase. context is called only for a pause that becomes an event,
    // while the buffer lock is held.
    template<typename PauseClock, typename Context>
    void on_stop(long generation, PauseClock&& pause_clock, Context&& context) noexcept
    {
        static_assert(std::is_nothrow_invocable_r_v<std::int64_t, PauseClock&>);
        static_assert(std::is_nothrow_invocable_r_v<EventContext, Context&>);
        if (!is_generation(generation) || !installed_.load(std::memory_order_acquire)) {
            return;
        }

        const auto gen = static_cast<std::size_t>(generation);
        // Taken even when the pause is lost, so that a later stop cannot pair with it.
        const std::int64_t start_ns = start_ns_[gen].exchange(0, std::memory_order_relaxed);
        if (start_ns == 0) {
            count_skipped();
            return;
        }
        const std::uint64_t start_session = start_session_[gen].load(std::memory_order_relaxed);
        // pause_clock may block in tests so a restart or stop can run between taking the
        // start and the buffer lock; the checks below drop that stale pause.
        const std::int64_t pause_ns = pause_clock() - start_ns;
        if (pause_ns < 0 || !buffer_lock_.try_lock()) {
            count_skipped();
            return;
        }
        // Session catches begin()/restart. installed_ catches end()/stop without a
        // restart: end() does not bump session_epoch_, and a final drain may already
        // have swapped the window before we take this lock.
        if (start_session != session_epoch_.load(std::memory_order_relaxed) ||
            !installed_.load(std::memory_order_acquire)) {
            count_skipped();
            buffer_lock_.unlock();
            return;
        }
        record(windows_[active_], gen, pause_ns, context);
        buffer_lock_.unlock();
    }

    // Begins an empty window with this threshold and drops the start times, so that a new
    // stop cannot pair with an older start. Does not install: set_installed(true) once the
    // callback is registered. False when the buffer lock stayed busy.
    bool begin(std::int64_t threshold_ns) noexcept
    {
        if (!buffer_lock_.lock_with_spin()) {
            return false;
        }
        // New session so an in-flight stop that already took its start cannot record here.
        session_epoch_.fetch_add(1, std::memory_order_relaxed);
        windows_[active_].clear();
        skipped_.store(0, std::memory_order_relaxed);
        threshold_ns_.store(threshold_ns, std::memory_order_relaxed);
        buffer_lock_.unlock();
        clear_starts();
        return true;
    }

    void set_installed(bool value) noexcept { installed_.store(value, std::memory_order_release); }

    bool installed() const noexcept { return installed_.load(std::memory_order_acquire); }

    // Makes the callback inert and drops the start times. The window stays for a last drain.
    void end() noexcept
    {
        set_installed(false);
        clear_starts();
    }

    // Only in a fork child: the threads that held either lock or set a start time are not
    // there. The installed flag and the threshold stay, because the child's gc.callbacks
    // still holds the callback.
    void reset_after_fork() noexcept
    {
        buffer_lock_.reset();
        drain_lock_.reset();
        clear_starts();
        for (Window& window : windows_) {
            window.clear();
        }
        skipped_.store(0, std::memory_order_relaxed);
        // Bump so a Drain that outlived the fork does not clear or unlock after a new drain.
        reset_epoch_.fetch_add(1, std::memory_order_relaxed);
    }

    // The flags and the active window, for tests and debug logs. Empty when the buffer lock
    // stayed busy.
    std::optional<State> read_state() noexcept
    {
        State state;
        state.drain_busy = drain_lock_.is_locked();
        if (!buffer_lock_.lock_with_spin()) {
            return std::nullopt;
        }
        const Window& window = windows_[active_];
        state.pause_count = window.pause_count;
        state.pause_total_ns = window.pause_total_ns;
        state.event_count = window.event_count;
        state.dropped_pauses = window.dropped_pauses;
        state.dropped_pause_ns = window.dropped_pause_ns;
        buffer_lock_.unlock();

        state.installed = installed_.load(std::memory_order_acquire);
        state.threshold_ns = threshold_ns_.load(std::memory_order_relaxed);
        for (const auto& start_ns : start_ns_) {
            if (start_ns.load(std::memory_order_relaxed) != 0) {
                ++state.starts_in_flight;
            }
        }
        state.skipped = skipped_.load(std::memory_order_relaxed);
        return state;
    }

  private:
    static bool is_generation(long generation) noexcept
    {
        return generation >= 0 && static_cast<unsigned long>(generation) < generation_count;
    }

    template<typename Context>
    void record(Window& window, std::size_t generation, std::int64_t pause_ns, Context& context) noexcept
    {
        if (pause_ns >= threshold_ns_.load(std::memory_order_relaxed)) {
            const std::size_t i = window.event_count;
            if (i < max_events && (i < short_pause_event_limit || pause_ns >= long_pause_ns)) {
                window.events[i] = Event{ generation, pause_ns, context() };
                window.event_count = i + 1;
                return;
            }
            window.dropped_pauses += 1;
            window.dropped_pause_ns += pause_ns;
        }
        window.pause_count[generation] += 1;
        window.pause_total_ns[generation] += pause_ns;
    }

    void clear_starts() noexcept
    {
        for (auto& start_ns : start_ns_) {
            start_ns.store(0, std::memory_order_relaxed);
        }
        for (auto& start_session : start_session_) {
            start_session.store(0, std::memory_order_relaxed);
        }
    }

    void count_skipped() noexcept { skipped_.fetch_add(1, std::memory_order_relaxed); }

    std::atomic<bool> installed_{ false };
    std::atomic<std::int64_t> threshold_ns_{ no_events };
    // 0 means no start. CPython runs one collection at a time per interpreter, so one thread
    // at a time writes these.
    std::array<std::atomic<std::int64_t>, generation_count> start_ns_{};
    // Session that wrote the matching start_ns_. begin() bumps session_epoch_.
    std::array<std::atomic<std::uint64_t>, generation_count> start_session_{};
    std::atomic<std::uint64_t> session_epoch_{ 0 };
    // Bumped in reset_after_fork() so a stale Drain destructor stays inert.
    std::atomic<std::uint64_t> reset_epoch_{ 0 };
    std::atomic<std::uint64_t> skipped_{ 0 };
    TryLock buffer_lock_;
    TryLock drain_lock_;
    // Which window the callback writes, guarded by buffer_lock_. drain() owns the other one
    // while it holds drain_lock_.
    std::size_t active_ = 0;
    std::array<Window, 2> windows_{};
};

// The extension keeps one for the life of the process. Nothing to destroy at exit, when a
// collection can still run the callback after static destructors.
static_assert(std::is_trivially_destructible_v<Tracker>);

} // namespace Datadog::gc_pause
