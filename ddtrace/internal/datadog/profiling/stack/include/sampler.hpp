#pragma once

#define PY_SSIZE_T_CLEAN
#define Py_BUILD_CORE
#include <Python.h>

#include <algorithm>
#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <exception>
#include <mutex>
#include <optional>
#include <random>
#include <string>
#include <typeinfo>
#include <vector>

#include "constants.hpp"

#include "echion/interp.h"
#include "echion/task_name.h"
#include "echion/timing.h"

class EchionSampler;

namespace Datadog {

// The unexpected exception that terminated the sampling thread. type_name is the raw
// (mangled, on gcc/clang) result of typeid(e).name().
struct SamplingThreadError
{
    std::string type_name;
    std::string message;
};

enum class PauseResult : std::uint8_t
{
    Paused,     // sampler was running and is now paused
    NotRunning, // sampler was not running (nothing to pause)
    Timeout,    // sampler is running but did not pause within the timeout
};

class Sampler
{
    // This class manages the initialization of echion as well as the sampling thread.
    // The underlying echion instance it manages keeps much of its state globally, so this class is a singleton in order
    // to keep it aligned with the echion state.
    std::unique_ptr<EchionSampler> echion;

    // The sampling interval is atomic because it needs to be safely propagated to the sampling thread
    std::atomic<microsecond_t> sample_interval_us{ g_default_sampling_period_us };

    // This is not a running total of the number of launched threads; it is a sequence for the
    // transactions upon the sampling threads (usually starts + stops). This allows threads to be
    // stopped or started in a straightforward manner without finer-grained control (locks)
    std::atomic<uint64_t> thread_seq_num{ 0 };

    // Sampling cycles started: counted at the top of the sampling loop, after its thread_seq_num check.
    // Read only by tests.
    std::atomic<uint64_t> sampling_cycles_started_{ 0 };

    // Thread exit synchronization - allows stop() to wait for the sampling thread to exit.
    // The mutex + condition variable pair is used to avoid the "lost wake-up" race condition
    // where stop() could miss the notification and hang forever (or until timeout).
    std::atomic<bool> thread_running{ false };
    // Whether the sampler is currently active. Unlike thread_running (which tracks
    // the thread's actual lifecycle) this is set synchronously in start/stop, so
    // it is not subject to the sampling-thread startup race.
    // It becomes false in stop and also when the sampling thread aborts on an
    // unexpected exception, since the sampler is then no longer active.
    // prefork reads this to decide whether to restart the sampler after fork,
    // ensuring a sampler that stopped due to an error is not silently restarted.
    std::atomic<bool> sampler_active_{ false };
    std::mutex thread_exit_mutex;
    std::condition_variable thread_exit_cv;

    // Set when stop() timed out and left the native call registry to the sampling thread that was still running.
    // A forked child inherits it: its registry holds the same entries and its next start() clears them.
    std::atomic<bool> native_call_registry_reset_pending_{ false };

    // Pause synchronization — allows the faulthandler wrapper to temporarily
    // suspend sampling so signal handlers can be safely swapped without racing
    // with in-flight safe_memcpy calls.
    std::atomic<bool> pause_requested_{ false };
    std::atomic<bool> paused_{ false };
    std::mutex pause_mutex_;
    std::condition_variable pause_cv_;

    // Set when the sampling thread aborts on an unexpected exception. The sampling thread
    // has no GIL, so the failure is stashed here for the Python side to drain and report.
    std::mutex sampling_thread_error_mutex_;
    std::optional<SamplingThreadError> sampling_thread_error_;
    void record_sampling_thread_error(const std::exception& e);

    // This is a singleton, so no public constructor
    Sampler();

    // One-time setup of echion
    void one_time_setup();

    // Internal perf counters
    uint64_t process_count = 0;
    uint64_t sampler_thread_count = 0;

    bool do_adaptive_sampling = true;
    double target_overhead = g_target_overhead;
    microsecond_t max_sampling_period_us = g_max_sampling_period_us;
    unsigned int max_threads_per_sample = g_default_max_threads_per_sample;
    bool gc_tracking_enabled_ = false;
    std::minstd_rand rng{ std::random_device{}() };
    std::vector<InterpreterInfo> interpreter_candidates;

    struct ThreadCandidate
    {
        PyThreadState tstate;
        PyObject* gc_frame;
    };
    std::vector<ThreadCandidate> thread_candidates;
    void adapt_sampling_interval();

    // Whether the sampling thread launched with seq_num has been asked to exit.
    bool stop_requested(uint64_t seq_num) const { return seq_num != thread_seq_num.load(std::memory_order_relaxed); }

    // Counts the per-thread samples started, so that tests can wait for the sampling thread to be inside a sample.
    std::atomic<size_t> started_thread_sample_count_{ 0 };

    // Captures one sampling cycle across all threads (or a reservoir-sampled subset thereof
    // when max_threads_per_sample is set). Returns the number of threads sampled successfully;
    // the caller records it with the other end-of-cycle stats.
    size_t capture_samples(microsecond_t wall_time_us, uint64_t seq_num);

    // Rolling window for p_stable: ring buffer of process_delta values (us CPU per adapt window).
    // p_stable is the p-th percentile of this buffer, giving a stable estimate of app CPU usage
    // that doesn't collapse to zero during brief idle periods.
    std::vector<double> process_delta_window;
    size_t process_delta_window_head = 0;

    // Baseline CPU budget (us per adapt window) corresponding to an absolute floor overhead.
    // Derived from baseline_core_pct at configuration time; keeps the profiler sampling even
    // when app CPU is near 0.
    double baseline_cpu_us_per_adapt_window = 0.0;

    // Percentile (0..1) used for p_stable; configurable, default p95.
    double p_stable_percentile_frac = 0.95;

    // Fast-copy startup warmup in seconds.
    double fast_copy_warmup_seconds = 15.0;

    // Rolling window duration in seconds; controls the ring buffer capacity.
    uint32_t p_stable_window_s = 600;

    // Tracks whether the sampler was running when prefork was called,
    // so that postfork_parent/restart_after_fork can restore it.
    bool was_running_at_fork_{ false };

    void atfork_child();
    void register_current_thread_if_missing();
    friend void stack_atfork_prepare();
    friend void stack_atfork_parent();
    friend void stack_atfork_child();

  public:
    // Singleton instance
    static Sampler& get();

    // Accessor for EchionSampler
    EchionSampler& get_echion() { return *echion; }

    // Returns false without launching a thread if the previous sampling thread is still running.
    bool start();
    // Returns false if the sampling thread did not exit within the timeout. It keeps running until its
    // current cycle ends, so the caller must not free state that the thread reads.
    [[nodiscard]] bool stop();
    PauseResult pause();
    void resume();
    void register_fork_cleanup();
    void register_thread(uint64_t id, uint64_t native_id, const char* name);
    void unregister_thread(uint64_t id);
    void track_asyncio_loop(uintptr_t thread_id, PyObject* loop);
    void init_asyncio(PyObject* _asyncio_scheduled_tasks, PyObject* _asyncio_eager_tasks);
    void link_tasks(PyObject* parent, PyObject* child);
    void weak_link_tasks(PyObject* parent, PyObject* child);
    void sampling_thread(const uint64_t seq_num);
    void track_greenlet(uintptr_t greenlet_id, TaskName name, PyObject* frame);
    void untrack_greenlet(uintptr_t greenlet_id);
    void link_greenlets(uintptr_t parent, uintptr_t child);
    void record_greenlet_switch(uintptr_t origin_id,
                                PyObject* origin_frame,
                                uintptr_t target_id,
                                PyObject* target_frame,
                                bool update_target_frame);
    void set_uvloop_mode(uintptr_t thread_id, bool value);

    // The Python side dynamically adjusts the sampling rate based on overhead, so we need to be able to update our
    // own intervals accordingly.  Rather than a preemptive measure, we assume the rate is ~fairly stable and just
    // update the next rate with the latest interval. This is not perfect because the adjustment is based on
    // self-time, and we're not currently accounting for the echion self-time.
    void set_interval(double new_interval);
    bool set_max_frames(uint64_t value);
    [[nodiscard]] size_t max_frames() const;
    [[nodiscard]] size_t frame_cache_capacity() const;
    bool is_running() const { return thread_running.load(); }
    // Test-only. Once it has grown, the sampling thread is in a cycle that takes the profile lock before it
    // checks thread_seq_num again, unless the cycle ends early (pause, error, or no safe memory copy).
    uint64_t sampling_cycles_started_for_test() const
    {
        return sampling_cycles_started_.load(std::memory_order_relaxed);
    }
    [[nodiscard]] size_t started_thread_sample_count_for_test() const
    {
        return started_thread_sample_count_.load(std::memory_order_relaxed);
    }
    void set_native_call_registry_reset_pending(bool value) { native_call_registry_reset_pending_.store(value); }

    // Returns the error that terminated the sampling thread, clearing it so it is
    // reported at most once.
    std::optional<SamplingThreadError> take_sampling_thread_error();

    void set_adaptive_sampling(bool value) { do_adaptive_sampling = value; }
    void set_target_overhead(double value) { target_overhead = value; }
    void set_max_sampling_period(microsecond_t max_interval_us)
    {
        max_sampling_period_us = std::clamp(max_interval_us,
                                            static_cast<microsecond_t>(g_min_sampling_period_us),
                                            static_cast<microsecond_t>(g_max_sampling_period_us));
    }
    [[nodiscard]] microsecond_t max_sampling_period() const { return max_sampling_period_us; }
    void set_max_threads_per_sample(unsigned int value) { max_threads_per_sample = value; }
    void set_max_tasks_per_sample(unsigned int value);
    void set_gc_enabled(bool value) { gc_tracking_enabled_ = value; }
    bool gc_enabled() const { return gc_tracking_enabled_; }

    // Set the absolute overhead floor as "core percent" units (1 = 0.01 core = 10 mcores).
    // Converted to us of CPU budget per adaptation window.
    void set_baseline_core_pct(double value)
    {
        baseline_cpu_us_per_adapt_window = value * 0.01 * g_adaptive_sampling_interval_us;
    }

    // Set the rolling window duration (seconds) over which p_stable is computed.
    void set_p_stable_window_s(uint32_t value) { p_stable_window_s = value; }

    // Set the percentile (0–100) used to compute p_stable from the rolling window.
    void set_p_stable_percentile(double percentile) { p_stable_percentile_frac = percentile / 100.0; }

    void set_fast_copy_warmup_seconds(double value) { fast_copy_warmup_seconds = value; }

    // Delegates to the StackRenderer to clear its caches after fork
    void postfork_child();

    // Record whether the Sampler was running before fork
    void prefork();

    // Restart the sampling thread in the parent after fork
    void postfork_parent();

    // Restart the sampler after fork if it was running.
    // Returns true if start() was invoked and succeeded.
    bool restart_after_fork();
};

void
update_fast_copy_process_flags();

} // namespace Datadog
