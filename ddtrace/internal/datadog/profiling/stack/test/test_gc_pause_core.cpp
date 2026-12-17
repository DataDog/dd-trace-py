#include "gc_pause/_gc_pause_core.hpp"

#include <gtest/gtest.h>

#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <initializer_list>
#include <memory>
#include <optional>
#include <pthread.h>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>

using Datadog::gc_pause::EventContext;
using Datadog::gc_pause::generation_count;
using Datadog::gc_pause::long_pause_ns;
using Datadog::gc_pause::long_pause_reserved_events;
using Datadog::gc_pause::max_events;
using Datadog::gc_pause::no_events;
using Datadog::gc_pause::short_pause_event_limit;
using Datadog::gc_pause::Tracker;

namespace {

// A clock the test sets, counting its reads.
struct FakeClock
{
    std::int64_t now_ns = 1'000;
    int reads = 0;

    std::int64_t operator()() noexcept
    {
        ++reads;
        return now_ns;
    }
};

// An event context the test sets, counting its reads.
struct FakeContext
{
    EventContext context{ 5'000, 11, 22 };
    int reads = 0;

    EventContext operator()() noexcept
    {
        ++reads;
        return context;
    }
};

// Two windows of 1,024 events are about 80 KB, so keep trackers off the stack.
std::unique_ptr<Tracker>
installed_tracker(std::int64_t threshold_ns)
{
    auto tracker = std::make_unique<Tracker>();
    EXPECT_TRUE(tracker->begin(threshold_ns));
    tracker->set_installed(true);
    return tracker;
}

// One collection with the given pause, on fresh fake clocks.
void
collect(Tracker& tracker, long generation, std::int64_t pause_ns)
{
    FakeClock clock;
    FakeContext context;
    tracker.on_start(generation, clock);
    clock.now_ns += pause_ns;
    tracker.on_stop(generation, clock, context);
}

Tracker::State
state_of(Tracker& tracker)
{
    const std::optional<Tracker::State> state = tracker.read_state();
    EXPECT_TRUE(state.has_value());
    return state.value_or(Tracker::State{});
}

} // namespace

TEST(GCPauseCoreTest, PauseBelowThresholdGoesToTotals)
{
    auto tracker = installed_tracker(1'000);
    FakeClock clock;
    FakeContext context;

    tracker->on_start(1, clock);
    clock.now_ns += 400;
    tracker->on_stop(1, clock, context);

    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    EXPECT_EQ(drain.window().pause_count[1], 1U);
    EXPECT_EQ(drain.window().pause_total_ns[1], 400);
    EXPECT_EQ(drain.window().event_count, 0U);
    EXPECT_EQ(drain.window().dropped_pauses, 0U);
    EXPECT_EQ(drain.skipped(), 0U);
    EXPECT_EQ(clock.reads, 2);
    EXPECT_EQ(context.reads, 0);
}

TEST(GCPauseCoreTest, PauseAtThresholdBecomesEventOutsideTotals)
{
    auto tracker = installed_tracker(1'000);
    FakeClock clock;
    FakeContext context;

    tracker->on_start(2, clock);
    clock.now_ns += 1'000;
    tracker->on_stop(2, clock, context);

    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    const auto& window = drain.window();
    ASSERT_EQ(window.event_count, 1U);
    EXPECT_EQ(window.events[0].generation, 2U);
    EXPECT_EQ(window.events[0].pause_ns, 1'000);
    EXPECT_EQ(window.events[0].context.end_monotonic_ns, 5'000);
    EXPECT_EQ(window.events[0].context.thread_id, 11U);
    EXPECT_EQ(window.events[0].context.native_thread_id, 22U);
    EXPECT_EQ(window.pause_count[2], 0U);
    EXPECT_EQ(window.pause_total_ns[2], 0);
    EXPECT_EQ(context.reads, 1);
}

TEST(GCPauseCoreTest, NoEventsThresholdKeepsEveryPauseInTotals)
{
    auto tracker = installed_tracker(no_events);
    collect(*tracker, 2, 10 * long_pause_ns);

    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    EXPECT_EQ(drain.window().event_count, 0U);
    EXPECT_EQ(drain.window().pause_count[2], 1U);
    EXPECT_EQ(drain.window().dropped_pauses, 0U);
}

TEST(GCPauseCoreTest, ShortPausesStopAtTheReservedSlots)
{
    auto tracker = installed_tracker(0);
    for (std::size_t i = 0; i < short_pause_event_limit + 10; ++i) {
        collect(*tracker, 0, 5);
    }

    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    const auto& window = drain.window();
    EXPECT_EQ(window.event_count, short_pause_event_limit);
    EXPECT_EQ(window.dropped_pauses, 10U);
    EXPECT_EQ(window.dropped_pause_ns, 50);
    EXPECT_EQ(window.pause_count[0], 10U);
    EXPECT_EQ(window.pause_total_ns[0], 50);
}

TEST(GCPauseCoreTest, LongPausesFillTheReservedSlotsThenDrop)
{
    auto tracker = installed_tracker(0);
    for (std::size_t i = 0; i < short_pause_event_limit; ++i) {
        collect(*tracker, 0, 5);
    }
    collect(*tracker, 0, 5);
    for (std::size_t i = 0; i < long_pause_reserved_events + 3; ++i) {
        collect(*tracker, 2, long_pause_ns);
    }

    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    const auto& window = drain.window();
    ASSERT_EQ(window.event_count, max_events);
    EXPECT_EQ(window.events[short_pause_event_limit].generation, 2U);
    EXPECT_EQ(window.events[max_events - 1].pause_ns, long_pause_ns);
    // The short pause past the limit, and the 3 long pauses past the cap.
    EXPECT_EQ(window.dropped_pauses, 4U);
    EXPECT_EQ(window.dropped_pause_ns, 5 + 3 * long_pause_ns);
    EXPECT_EQ(window.pause_count[0], 1U);
    EXPECT_EQ(window.pause_count[2], 3U);
    EXPECT_EQ(window.pause_total_ns[2], 3 * long_pause_ns);
}

TEST(GCPauseCoreTest, ContextReadOnlyForKeptEvents)
{
    auto tracker = installed_tracker(100);
    FakeClock clock;
    FakeContext context;
    auto pause = [&](std::int64_t pause_ns) {
        tracker->on_start(0, clock);
        clock.now_ns += pause_ns;
        tracker->on_stop(0, clock, context);
    };

    pause(50);
    EXPECT_EQ(context.reads, 0);
    pause(150);
    EXPECT_EQ(context.reads, 1);
    for (std::size_t i = 1; i < max_events + 5; ++i) {
        pause(long_pause_ns);
    }
    // Pauses past the cap read no context.
    EXPECT_EQ(context.reads, static_cast<int>(max_events));
}

TEST(GCPauseCoreTest, StopWithoutStartIsSkippedWithoutReadingTheClock)
{
    auto tracker = installed_tracker(0);
    FakeClock clock;
    FakeContext context;

    tracker->on_stop(0, clock, context);

    EXPECT_EQ(clock.reads, 0);
    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    EXPECT_EQ(drain.skipped(), 1U);
    EXPECT_EQ(drain.window().pause_count[0], 0U);
    EXPECT_EQ(drain.window().event_count, 0U);
}

TEST(GCPauseCoreTest, NegativePauseIsSkipped)
{
    auto tracker = installed_tracker(0);
    FakeClock clock;
    FakeContext context;

    tracker->on_start(1, clock);
    clock.now_ns -= 1;
    tracker->on_stop(1, clock, context);

    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    EXPECT_EQ(drain.skipped(), 1U);
    EXPECT_EQ(drain.window().pause_count[1], 0U);
    EXPECT_EQ(drain.window().event_count, 0U);
}

TEST(GCPauseCoreTest, InvalidGenerationsAreIgnored)
{
    auto tracker = installed_tracker(0);
    FakeClock clock;
    FakeContext context;

    for (const long generation : { -1L, static_cast<long>(generation_count), 1000L }) {
        tracker->on_start(generation, clock);
        tracker->on_stop(generation, clock, context);
    }

    EXPECT_EQ(clock.reads, 0);
    const Tracker::State state = state_of(*tracker);
    EXPECT_EQ(state.starts_in_flight, 0U);
    EXPECT_EQ(state.skipped, 0U);
    EXPECT_EQ(state.event_count, 0U);
}

TEST(GCPauseCoreTest, NotInstalledIgnoresBothPhases)
{
    auto tracker = std::make_unique<Tracker>();
    FakeClock clock;
    FakeContext context;

    tracker->on_start(0, clock);
    tracker->on_stop(0, clock, context);

    EXPECT_EQ(clock.reads, 0);
    const Tracker::State state = state_of(*tracker);
    EXPECT_FALSE(state.installed);
    EXPECT_EQ(state.starts_in_flight, 0U);
    EXPECT_EQ(state.skipped, 0U);
}

TEST(GCPauseCoreTest, EndDropsStartsSoARestartCannotPairWithThem)
{
    auto tracker = installed_tracker(0);
    FakeClock clock;
    FakeContext context;

    tracker->on_start(2, clock);
    EXPECT_EQ(state_of(*tracker).starts_in_flight, 1U);
    tracker->end();
    EXPECT_FALSE(state_of(*tracker).installed);
    EXPECT_EQ(state_of(*tracker).starts_in_flight, 0U);

    tracker->set_installed(true);
    clock.now_ns += long_pause_ns;
    tracker->on_stop(2, clock, context);

    const Tracker::State state = state_of(*tracker);
    EXPECT_EQ(state.skipped, 1U);
    EXPECT_EQ(state.event_count, 0U);
    EXPECT_EQ(state.pause_count[2], 0U);
}

TEST(GCPauseCoreTest, EndKeepsTheWindowForALastDrain)
{
    auto tracker = installed_tracker(no_events);
    collect(*tracker, 0, 7);
    tracker->end();

    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    EXPECT_EQ(drain.window().pause_count[0], 1U);
    EXPECT_EQ(drain.window().pause_total_ns[0], 7);
}

TEST(GCPauseCoreTest, BeginEmptiesTheWindowAndSetsTheThreshold)
{
    auto tracker = installed_tracker(0);
    collect(*tracker, 0, 7);
    FakeClock clock;
    FakeContext context;
    tracker->on_stop(1, clock, context);
    tracker->on_start(2, clock);

    ASSERT_TRUE(tracker->begin(no_events));

    const Tracker::State state = state_of(*tracker);
    EXPECT_TRUE(state.installed);
    EXPECT_EQ(state.threshold_ns, no_events);
    EXPECT_EQ(state.event_count, 0U);
    EXPECT_EQ(state.skipped, 0U);
    EXPECT_EQ(state.starts_in_flight, 0U);
}

TEST(GCPauseCoreTest, DrainSwapsWindowsAndClearsTheDrainedOne)
{
    auto tracker = installed_tracker(no_events);
    collect(*tracker, 0, 3);
    {
        Tracker::Drain drain(*tracker);
        ASSERT_TRUE(drain.acquired());
        EXPECT_EQ(drain.window().pause_count[0], 1U);

        // Collections during a drain land in the other window.
        collect(*tracker, 1, 4);
        EXPECT_EQ(drain.window().pause_count[1], 0U);
        EXPECT_EQ(state_of(*tracker).pause_count[1], 1U);
        EXPECT_TRUE(state_of(*tracker).drain_busy);
    }
    EXPECT_FALSE(state_of(*tracker).drain_busy);

    {
        Tracker::Drain drain(*tracker);
        ASSERT_TRUE(drain.acquired());
        EXPECT_EQ(drain.window().pause_count[0], 0U);
        EXPECT_EQ(drain.window().pause_count[1], 1U);
        EXPECT_EQ(drain.window().pause_total_ns[1], 4);
    }

    // The first window was cleared when its drain ended, and it is active again.
    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    EXPECT_EQ(drain.window().pause_count[0], 0U);
    EXPECT_EQ(drain.window().pause_count[1], 0U);
}

TEST(GCPauseCoreTest, NestedDrainIsNotAcquiredAndTheDataWaits)
{
    auto tracker = installed_tracker(no_events);
    Tracker::Drain outer(*tracker);
    ASSERT_TRUE(outer.acquired());

    collect(*tracker, 2, 9);
    {
        Tracker::Drain nested(*tracker);
        EXPECT_FALSE(nested.acquired());
    }
    // The failed drain did not release the outer one's lock.
    EXPECT_TRUE(state_of(*tracker).drain_busy);
    EXPECT_EQ(state_of(*tracker).pause_count[2], 1U);
}

// A stop that runs while another stop holds the buffer lock, as a collection would if the
// callback ever reentered.
struct ReenteringContext
{
    Tracker* owner;
    FakeClock* inner_clock;

    EventContext operator()() noexcept
    {
        FakeContext inner_context;
        owner->on_stop(1, *inner_clock, inner_context);
        return EventContext{};
    }
};

TEST(GCPauseCoreTest, ContendedStopIsSkippedAndDoesNotWait)
{
    auto tracker = installed_tracker(0);
    FakeClock inner_clock;
    tracker->on_start(1, inner_clock);
    inner_clock.now_ns += 5;
    ReenteringContext reentering{ tracker.get(), &inner_clock };

    FakeClock clock;
    tracker->on_start(0, clock);
    clock.now_ns += 5;
    tracker->on_stop(0, clock, reentering);

    Tracker::Drain drain(*tracker);
    ASSERT_TRUE(drain.acquired());
    EXPECT_EQ(drain.window().event_count, 1U);
    EXPECT_EQ(drain.window().events[0].generation, 0U);
    EXPECT_EQ(drain.window().pause_count[1], 0U);
    EXPECT_EQ(drain.skipped(), 1U);
    // The lost stop still took its start.
    EXPECT_EQ(state_of(*tracker).starts_in_flight, 0U);
}

// Tries a drain and a state read while the stop that called it holds the buffer lock.
struct DrainingContext
{
    Tracker* owner;
    bool* drain_acquired;
    bool* state_read;

    EventContext operator()() noexcept
    {
        {
            Tracker::Drain drain(*owner);
            *drain_acquired = drain.acquired();
        }
        *state_read = owner->read_state().has_value();
        return EventContext{};
    }
};

TEST(GCPauseCoreTest, DrainGivesUpWhileTheBufferLockStaysBusy)
{
    auto tracker = installed_tracker(0);
    bool drain_acquired = true;
    bool state_read = true;
    DrainingContext draining{ tracker.get(), &drain_acquired, &state_read };

    FakeClock clock;
    tracker->on_start(0, clock);
    clock.now_ns += 5;
    tracker->on_stop(0, clock, draining);

    EXPECT_FALSE(drain_acquired);
    EXPECT_FALSE(state_read);
    const Tracker::State state = state_of(*tracker);
    // The drain that gave up released its own lock.
    EXPECT_FALSE(state.drain_busy);
    EXPECT_EQ(state.event_count, 1U);
}

// Tries a begin while the stop that called it holds the buffer lock.
struct BeginningContext
{
    Tracker* owner;
    bool* began;

    EventContext operator()() noexcept
    {
        *began = owner->begin(no_events);
        return EventContext{};
    }
};

TEST(GCPauseCoreTest, BeginGivesUpWhileTheBufferLockStaysBusy)
{
    auto tracker = installed_tracker(10);
    collect(*tracker, 1, 7);
    FakeClock clock;
    tracker->on_start(2, clock);
    bool began = true;
    BeginningContext beginning{ tracker.get(), &began };

    tracker->on_start(0, clock);
    clock.now_ns += 10;
    tracker->on_stop(0, clock, beginning);

    EXPECT_FALSE(began);
    const Tracker::State state = state_of(*tracker);
    EXPECT_EQ(state.threshold_ns, 10);
    EXPECT_EQ(state.pause_count[1], 1U);
    EXPECT_EQ(state.event_count, 1U);
    EXPECT_EQ(state.starts_in_flight, 1U);
}

TEST(GCPauseCoreTest, ResetAfterForkClearsStateAndKeepsTheInstall)
{
    auto tracker = installed_tracker(123);
    collect(*tracker, 0, 200);
    collect(*tracker, 1, 7);
    FakeClock clock;
    FakeContext context;
    tracker->on_stop(2, clock, context);
    tracker->on_start(2, clock);

    tracker->reset_after_fork();

    const Tracker::State state = state_of(*tracker);
    EXPECT_TRUE(state.installed);
    EXPECT_EQ(state.threshold_ns, 123);
    EXPECT_EQ(state.starts_in_flight, 0U);
    EXPECT_EQ(state.skipped, 0U);
    EXPECT_EQ(state.event_count, 0U);
    EXPECT_EQ(state.pause_count[1], 0U);
    EXPECT_FALSE(state.drain_busy);
}

// A Drain that outlives reset_after_fork() must not clear a later window or unlock a
// newer drain's lock.
TEST(GCPauseCoreTest, StaleDrainDestructorAfterResetIsInert)
{
    auto tracker = installed_tracker(0);
    auto outer = std::make_unique<Tracker::Drain>(*tracker);
    ASSERT_TRUE(outer->acquired());

    tracker->reset_after_fork();

    Tracker::Drain newer(*tracker);
    ASSERT_TRUE(newer.acquired());
    collect(*tracker, 0, 5);
    EXPECT_EQ(state_of(*tracker).event_count, 1U);
    EXPECT_TRUE(state_of(*tracker).drain_busy);

    outer.reset();

    EXPECT_EQ(state_of(*tracker).event_count, 1U);
    EXPECT_TRUE(state_of(*tracker).drain_busy);
}

// Holds in the stop clock after the start was taken, so begin() can restart first.
struct HoldUntilReleasedClock
{
    std::atomic<bool>* holding;
    std::atomic<bool>* may_continue;
    std::int64_t now_ns = 1'000;

    std::int64_t operator()() noexcept
    {
        holding->store(true, std::memory_order_release);
        while (!may_continue->load(std::memory_order_acquire)) {
            std::this_thread::yield();
        }
        return now_ns;
    }
};

// A stop that already took its start must not record into a window opened by a later begin().
TEST(GCPauseCoreTest, StaleStopAcrossRestartIsSkipped)
{
    auto tracker = installed_tracker(0);
    std::atomic<bool> holding{ false };
    std::atomic<bool> may_continue{ false };

    FakeClock start_clock;
    tracker->on_start(0, start_clock);

    HoldUntilReleasedClock stop_clock{ &holding, &may_continue, start_clock.now_ns + 5 };
    FakeContext context;
    std::thread stopper([&] { tracker->on_stop(0, stop_clock, context); });

    while (!holding.load(std::memory_order_acquire)) {
        std::this_thread::yield();
    }

    ASSERT_TRUE(tracker->begin(0));
    may_continue.store(true, std::memory_order_release);
    stopper.join();

    const Tracker::State state = state_of(*tracker);
    EXPECT_EQ(state.event_count, 0U);
    EXPECT_EQ(state.pause_count[0], 0U);
    EXPECT_EQ(state.skipped, 1U);
}

// Same race as above, but stop()/end() without begin(): session_epoch_ is unchanged, so
// only an installed_ recheck under the buffer lock drops the late record after the final drain.
TEST(GCPauseCoreTest, StaleStopAfterEndIsSkipped)
{
    auto tracker = installed_tracker(0);
    std::atomic<bool> holding{ false };
    std::atomic<bool> may_continue{ false };

    FakeClock start_clock;
    tracker->on_start(0, start_clock);

    HoldUntilReleasedClock stop_clock{ &holding, &may_continue, start_clock.now_ns + 5 };
    FakeContext context;
    std::thread stopper([&] { tracker->on_stop(0, stop_clock, context); });

    while (!holding.load(std::memory_order_acquire)) {
        std::this_thread::yield();
    }

    tracker->end();
    {
        Tracker::Drain drain(*tracker);
        ASSERT_TRUE(drain.acquired());
        EXPECT_EQ(drain.window().event_count, 0U);
    }

    may_continue.store(true, std::memory_order_release);
    stopper.join();

    const Tracker::State state = state_of(*tracker);
    EXPECT_EQ(state.event_count, 0U);
    EXPECT_EQ(state.pause_count[0], 0U);
    EXPECT_EQ(state.skipped, 1U);
    EXPECT_FALSE(state.drain_busy);
}

// Holds the buffer lock inside a stop until the test releases it.
struct BlockingContext
{
    std::atomic<bool>* is_holding;
    std::atomic<bool>* may_release;

    EventContext operator()() noexcept
    {
        is_holding->store(true);
        while (!may_release->load()) {
            std::this_thread::yield();
        }
        return EventContext{};
    }
};

struct HolderArgs
{
    Tracker* owner;
    BlockingContext* blocking;
};

void*
hold_buffer_lock(void* raw) noexcept
{
    auto* args = static_cast<HolderArgs*>(raw);
    FakeClock clock;
    args->owner->on_start(0, clock);
    clock.now_ns += 5;
    args->owner->on_stop(0, clock, *args->blocking);
    return nullptr;
}

// A real fork() while another thread holds the buffer lock: the child must not hang, and
// after the reset it records again.
TEST(GCPauseCoreTest, ForkWhileAnotherThreadHoldsTheBufferLock)
{
    auto tracker = installed_tracker(0);
    std::atomic<bool> holding{ false };
    std::atomic<bool> release{ false };
    BlockingContext blocking{ &holding, &release };
    HolderArgs args{ tracker.get(), &blocking };

    // Not std::thread: its state is on the heap, owned by the new thread, which the child does
    // not have, so Valgrind reports that state as lost when the child exits.
    pthread_t holder;
    ASSERT_EQ(pthread_create(&holder, nullptr, hold_buffer_lock, &args), 0);
    while (!holding.load()) {
        std::this_thread::yield();
    }

    const pid_t pid = fork();
    ASSERT_NE(pid, -1);
    if (pid == 0) {
        // No GoogleTest assertions in the child: report through the exit code.
        int failures = 0;
        collect(*tracker, 1, 5);
        failures += tracker->read_state().has_value() ? 1 : 0;
        {
            Tracker::Drain drain(*tracker);
            failures += drain.acquired() ? 2 : 0;
        }

        tracker->reset_after_fork();
        collect(*tracker, 1, 5);
        const std::optional<Tracker::State> after = tracker->read_state();
        failures += (after.has_value() && after->installed && after->event_count == 1) ? 0 : 4;
        {
            Tracker::Drain drain(*tracker);
            failures += (drain.acquired() && drain.window().event_count == 1) ? 0 : 8;
        }
        _exit(failures);
    }

    int status = 0;
    const pid_t waited = waitpid(pid, &status, 0);
    release.store(true);
    ASSERT_EQ(pthread_join(holder, nullptr), 0);
    ASSERT_EQ(waited, pid);
    ASSERT_TRUE(WIFEXITED(status));
    EXPECT_EQ(WEXITSTATUS(status), 0);

    // The parent keeps the pause its thread recorded.
    EXPECT_EQ(state_of(*tracker).event_count, 1U);
}

namespace {

// Valgrind runs one thread at a time and does not schedule them fairly, so a thread that
// busy-waits can keep another from running for minutes.
#if defined(DD_VALGRIND)
constexpr int race_collections = 20'000;
#else
constexpr int race_collections = 200'000;
#endif

// Lets the other thread of a race test run. A sleep, unlike a yield, blocks the thread, so
// Valgrind schedules the other one.
void
let_other_thread_run()
{
#if defined(DD_VALGRIND)
    std::this_thread::sleep_for(std::chrono::microseconds(100));
#else
    std::this_thread::yield();
#endif
}

} // namespace

// One thread runs collections while another drains and reads the state: ThreadSanitizer
// checks the locking, and every stop is reported exactly once.
TEST(GCPauseCoreTest, CallbackAndDrainRace)
{
    constexpr int collections = race_collections;
    // The collector waits at each checkpoint for a drain to finish, so drains overlap the
    // collections however the threads are scheduled.
    constexpr int checkpoints = 8;
    constexpr int collections_per_checkpoint = collections / checkpoints;
    // Long enough for Valgrind. A drain that never completes then fails the test instead of
    // hanging it until the ctest timeout.
    constexpr auto checkpoint_timeout = std::chrono::seconds(60);
    auto tracker = installed_tracker(0);
    std::atomic<bool> draining{ false };
    std::atomic<bool> done{ false };
    std::atomic<int> drains_during_collections{ 0 };
    std::atomic<bool> checkpoint_timed_out{ false };

    std::uint64_t reported = 0;
    auto take = [&reported](const Tracker::Drain& drained) {
        const auto& window = drained.window();
        reported += window.event_count + drained.skipped();
        for (std::size_t gen = 0; gen < generation_count; ++gen) {
            reported += window.pause_count[gen];
        }
    };

    std::thread collector([&] {
        while (!draining.load()) {
            std::this_thread::yield();
        }
        FakeClock clock;
        FakeContext context;
        for (int i = 0; i < collections; ++i) {
            if (i > 0 && i % collections_per_checkpoint == 0 && !checkpoint_timed_out.load()) {
                const int seen = drains_during_collections.load();
                const auto deadline = std::chrono::steady_clock::now() + checkpoint_timeout;
                while (drains_during_collections.load() == seen) {
                    if (std::chrono::steady_clock::now() > deadline) {
                        checkpoint_timed_out.store(true);
                        break;
                    }
                    let_other_thread_run();
                }
            }
            const long generation = i % static_cast<long>(generation_count);
            tracker->on_start(generation, clock);
            clock.now_ns += (i % 7 == 0) ? long_pause_ns : 3;
            tracker->on_stop(generation, clock, context);
        }
        done.store(true);
    });

    draining.store(true);
    while (!done.load()) {
        Tracker::Drain drain(*tracker);
        if (drain.acquired()) {
            take(drain);
            drains_during_collections.fetch_add(1);
        }
        (void)tracker->read_state();
#if defined(DD_VALGRIND)
        let_other_thread_run();
#endif
    }
    collector.join();
    EXPECT_FALSE(checkpoint_timed_out.load()) << "no drain completed at a checkpoint";

    Tracker::Drain last(*tracker);
    ASSERT_TRUE(last.acquired());
    take(last);
    EXPECT_EQ(reported, static_cast<std::uint64_t>(collections));
}
