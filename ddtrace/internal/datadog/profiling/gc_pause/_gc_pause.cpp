#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include "_gc_pause_core.hpp"
#include "dd_wrapper/include/clock.hpp"
#include "gc_callbacks.hpp"

#include <array>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <optional>
#include <time.h>
#include <type_traits>

namespace {

namespace gc_callbacks = Datadog::gc_callbacks;
namespace gc_pause = Datadog::gc_pause;

// One per process, never destroyed: a collection during exit can still run the callback.
constinit gc_pause::Tracker pause_tracker;

// start() and stop() share this so two threads never append or remove the callback at once.
// On free-threaded 3.13, append_once()'s list critical section is not enough by itself.
gc_pause::TryLock install_lock;

// Built once in the main interpreter and never freed, so that the callback keeps one
// identity in gc.callbacks however often this module is imported.
PyObject* generation_key = nullptr;
PyObject* gc_callback = nullptr;

struct HoldingInstallLock
{
    gc_pause::TryLock& lock;
    bool held;

    explicit HoldingInstallLock(gc_pause::TryLock& lock_) noexcept
      : lock(lock_)
      , held(lock_.lock_with_spin())
    {
    }

    ~HoldingInstallLock()
    {
        if (held) {
            lock.unlock();
        }
    }

    HoldingInstallLock(const HoldingInstallLock&) = delete;
    HoldingInstallLock& operator=(const HoldingInstallLock&) = delete;
};

struct Decref
{
    void operator()(PyObject* object) const noexcept { Py_DECREF(object); }
};
using Owned = std::unique_ptr<PyObject, Decref>;

// The clock behind time.thread_time_ns on Linux and macOS, so that a pause is the CPU time
// of the thread that collects. 0 when it fails, which the tracker takes as no start, or as a
// negative pause.
std::int64_t
thread_cpu_ns() noexcept
{
    timespec ts{ 0, 0 };
    if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts) != 0) {
        return 0;
    }
    return static_cast<std::int64_t>(ts.tv_sec) * 1'000'000'000 + ts.tv_nsec;
}

gc_pause::EventContext
current_event_context() noexcept
{
    // get_monotonic_ns() is the clock that push_monotonic_ns() converts from.
    return { Datadog::get_monotonic_ns(), PyThread_get_thread_ident(), PyThread_get_thread_native_id() };
}

// Never returns NULL and never leaves an exception set: CPython reports a failing callback
// as unraisable. Ignores arguments that CPython would not pass.
PyObject*
gc_pause_callback(PyObject* /* self */, PyObject* const* args, Py_ssize_t nargs) noexcept
{
    if (nargs == 2) {
        const gc_callbacks::Phase phase = gc_callbacks::parse_phase(args[0]);
        if (phase == gc_callbacks::Phase::start) {
            pause_tracker.on_start(gc_callbacks::parse_generation(args[1], generation_key), thread_cpu_ns);
        } else if (phase == gc_callbacks::Phase::stop) {
            pause_tracker.on_stop(
              gc_callbacks::parse_generation(args[1], generation_key), thread_cpu_ns, current_event_context);
        }
    }
    Py_RETURN_NONE;
}

// PyMethodDef stores every method as a PyCFunction. Going through void (*)() keeps
// -Wcast-function-type quiet, as CPython's _PyCFunction_CAST does.
template<typename Function>
PyCFunction
as_pycfunction(Function function) noexcept
{
    return reinterpret_cast<PyCFunction>(reinterpret_cast<void (*)()>(function));
}

PyMethodDef callback_def = {
    "_ddtrace_gc_pause_callback",
    as_pycfunction(gc_pause_callback),
    METH_FASTCALL,
    "Time garbage collection pauses for the GC Time profile.",
};

bool
require_main_interpreter(const char* function) noexcept
{
    if (PyInterpreterState_Get() == PyInterpreterState_Main()) {
        return true;
    }
    PyErr_Format(PyExc_RuntimeError, "_gc_pause.%s() only runs in the main interpreter", function);
    return false;
}

// None keeps no events. Thresholds past the int64 range keep none either.
bool
parse_threshold(PyObject* value, std::int64_t& threshold_ns) noexcept
{
    if (value == Py_None) {
        threshold_ns = gc_pause::no_events;
        return true;
    }
    if (!PyLong_Check(value)) {
        PyErr_Format(PyExc_TypeError, "threshold_ns must be an int or None, not %.200s", Py_TYPE(value)->tp_name);
        return false;
    }

    int overflow = 0;
    const long long ns = PyLong_AsLongLongAndOverflow(value, &overflow);
    if (ns == -1 && PyErr_Occurred()) {
        return false;
    }
    if (overflow < 0 || (overflow == 0 && ns < 0)) {
        PyErr_SetString(PyExc_ValueError, "threshold_ns must not be negative");
        return false;
    }
    threshold_ns = overflow > 0 ? gc_pause::no_events : ns;
    return true;
}

template<typename Int>
PyObject*
new_int(Int value) noexcept
{
    static_assert(std::is_integral_v<Int>);
    if constexpr (std::is_signed_v<Int>) {
        return PyLong_FromLongLong(value);
    } else {
        return PyLong_FromUnsignedLongLong(value);
    }
}

// A new tuple of Python ints, or NULL with an exception set.
template<typename... Ints>
PyObject*
int_tuple(Ints... values) noexcept
{
    Owned tuple(PyTuple_New(static_cast<Py_ssize_t>(sizeof...(values))));
    if (!tuple) {
        return nullptr;
    }
    Py_ssize_t i = 0;
    const auto set_next = [&tuple, &i](PyObject* item) noexcept {
        if (item == nullptr) {
            return false;
        }
        PyTuple_SET_ITEM(tuple.get(), i++, item);
        return true;
    };
    // && evaluates left to right and stops at the first failure, so no call runs with an
    // exception set.
    if (!(set_next(new_int(values)) && ...)) {
        return nullptr;
    }
    return tuple.release();
}

template<typename Int>
PyObject*
per_generation_tuple(const std::array<Int, gc_pause::generation_count>& values) noexcept
{
    static_assert(gc_pause::generation_count == 3);
    return int_tuple(values[0], values[1], values[2]);
}

// Must match window_fields.
enum WindowField : std::uint8_t
{
    pause_count_field,
    pause_total_ns_field,
    events_field,
    dropped_pauses_field,
    dropped_pause_ns_field,
    skipped_field,
    window_field_count,
};

PyStructSequence_Field window_fields[] = {
    { "pause_count", "Pauses below the event threshold or past the event cap, per generation" },
    { "pause_total_ns", "Their total pause time in nanoseconds, per generation" },
    { "events", "A (generation, pause_ns, end_monotonic_ns, thread_id, native_thread_id) tuple per event" },
    { "dropped_pauses", "Pauses at or above the threshold that missed the event cap, also in pause_count" },
    { "dropped_pause_ns", "Their total pause time in nanoseconds, also in pause_total_ns" },
    { "skipped", "Stops lost to lock contention or without a start, in no total" },
    { nullptr, nullptr },
};

PyStructSequence_Desc window_desc = {
    "ddtrace.internal.datadog.profiling.gc_pause._gc_pause.Window",
    "The garbage collection pauses since the previous drain().",
    window_fields,
    window_field_count,
};

// Steals item. False when item is NULL.
bool
set_field(PyObject* window, WindowField field, PyObject* item) noexcept
{
    if (item == nullptr) {
        return false;
    }
    PyStructSequence_SetItem(window, field, item);
    return true;
}

PyObject*
build_window(PyTypeObject* window_type, const gc_pause::Window& window, std::uint64_t skipped) noexcept
{
    // Snapshot on the heap before any Python allocation that can run GC. A fork during
    // those allocations can reset and clear the drained window in the child. A stack copy
    // is about 41 KiB and can blow a 32 KiB worker stack.
    static_assert(std::is_trivially_destructible_v<gc_pause::Window>);
    std::unique_ptr<gc_pause::Window, decltype(&PyMem_Free)> snapshot(
      static_cast<gc_pause::Window*>(PyMem_Malloc(sizeof(gc_pause::Window))), PyMem_Free);
    if (!snapshot) {
        return PyErr_NoMemory();
    }
    const gc_pause::Window& local = *std::construct_at(snapshot.get(), window);

    Owned result(PyStructSequence_New(window_type));
    if (!result) {
        return nullptr;
    }

    Owned events(PyTuple_New(static_cast<Py_ssize_t>(local.event_count)));
    if (!events) {
        return nullptr;
    }
    for (std::size_t i = 0; i < local.event_count; ++i) {
        const gc_pause::Event& event = local.events[i];
        PyObject* item = int_tuple(event.generation,
                                   event.pause_ns,
                                   event.context.end_monotonic_ns,
                                   event.context.thread_id,
                                   event.context.native_thread_id);
        if (item == nullptr) {
            return nullptr;
        }
        PyTuple_SET_ITEM(events.get(), static_cast<Py_ssize_t>(i), item);
    }

    PyObject* const out = result.get();
    if (!set_field(out, pause_count_field, per_generation_tuple(local.pause_count)) ||
        !set_field(out, pause_total_ns_field, per_generation_tuple(local.pause_total_ns)) ||
        !set_field(out, events_field, events.release()) ||
        !set_field(out, dropped_pauses_field, new_int(local.dropped_pauses)) ||
        !set_field(out, dropped_pause_ns_field, new_int(local.dropped_pause_ns)) ||
        !set_field(out, skipped_field, new_int(skipped))) {
        return nullptr;
    }
    return result.release();
}

PyObject*
build_state(const gc_pause::Tracker::State& state) noexcept
{
    using Keys = std::array<const char*, gc_pause::generation_count>;
    static constexpr Keys pause_count_keys = { "pause_count_0", "pause_count_1", "pause_count_2" };
    static constexpr Keys pause_total_ns_keys = { "pause_total_ns_0", "pause_total_ns_1", "pause_total_ns_2" };

    Owned dict(PyDict_New());
    if (!dict) {
        return nullptr;
    }
    const auto set = [&dict](const char* key, auto value) noexcept {
        Owned item(new_int(value));
        return item && PyDict_SetItemString(dict.get(), key, item.get()) == 0;
    };

    bool ok =
      set("installed", std::uint64_t{ state.installed }) &&
      set("threshold_ns", state.threshold_ns == gc_pause::no_events ? std::int64_t{ -1 } : state.threshold_ns) &&
      set("starts_in_flight", state.starts_in_flight) && set("event_count", state.event_count) &&
      set("dropped_pauses", state.dropped_pauses) && set("dropped_pause_ns", state.dropped_pause_ns) &&
      set("skipped", state.skipped) && set("drain_busy", std::uint64_t{ state.drain_busy });
    for (std::size_t gen = 0; ok && gen < gc_pause::generation_count; ++gen) {
        ok = set(pause_count_keys[gen], state.pause_count[gen]) &&
             set(pause_total_ns_keys[gen], state.pause_total_ns[gen]);
    }
    return ok ? dict.release() : nullptr;
}

struct ModuleState
{
    PyTypeObject* window_type;
};

ModuleState*
module_state(PyObject* module) noexcept
{
    return static_cast<ModuleState*>(PyModule_GetState(module));
}

// Installs the callback once and begins an empty window. A bad threshold changes nothing;
// any later failure leaves the tracker stopped.
PyObject*
gc_pause_start(PyObject* /* module */, PyObject* threshold) noexcept
{
    if (!require_main_interpreter("start")) {
        return nullptr;
    }
    std::int64_t threshold_ns = gc_pause::no_events;
    if (!parse_threshold(threshold, threshold_ns)) {
        return nullptr;
    }
    if (gc_callback == nullptr) {
        PyErr_SetString(PyExc_RuntimeError, "_gc_pause has no callback in this interpreter");
        return nullptr;
    }

    HoldingInstallLock guard(install_lock);
    if (!guard.held) {
        PyErr_SetString(PyExc_RuntimeError, "the GC pause tracker stayed busy");
        return nullptr;
    }

    pause_tracker.end();
    PyObject* callbacks = gc_callbacks::get_list();
    if (callbacks == nullptr) {
        return nullptr;
    }
    const int appended = gc_callbacks::append_once(callbacks, gc_callback);
    Py_DECREF(callbacks);
    if (appended < 0) {
        return nullptr;
    }
    // A callback that stays registered after this fails is inert, and the next start() finds it.
    if (!pause_tracker.begin(threshold_ns)) {
        PyErr_SetString(PyExc_RuntimeError, "the GC pause tracker stayed busy");
        return nullptr;
    }
    pause_tracker.set_installed(true);
    Py_RETURN_NONE;
}

// Stops recording, then removes the callback. When the removal fails, the callback stays
// registered but inert, and the next start() finds it.
PyObject*
gc_pause_stop(PyObject* /* module */, PyObject* /* unused */) noexcept
{
    if (!require_main_interpreter("stop")) {
        return nullptr;
    }

    HoldingInstallLock guard(install_lock);
    if (!guard.held) {
        PyErr_SetString(PyExc_RuntimeError, "the GC pause tracker stayed busy");
        return nullptr;
    }
    if (!pause_tracker.installed()) {
        Py_RETURN_NONE;
    }

    pause_tracker.end();
    PyObject* callbacks = gc_callbacks::get_list();
    if (callbacks == nullptr) {
        return nullptr;
    }
    const Py_ssize_t removed = gc_callbacks::remove_all(callbacks, gc_callback);
    Py_DECREF(callbacks);
    if (removed < 0) {
        return nullptr;
    }
    Py_RETURN_NONE;
}

PyObject*
gc_pause_drain(PyObject* module, PyObject* /* unused */) noexcept
{
    if (!require_main_interpreter("drain")) {
        return nullptr;
    }
    PyTypeObject* window_type = module_state(module)->window_type;

    gc_pause::Tracker::Drain drain(pause_tracker);
    if (!drain.acquired()) {
        Py_RETURN_NONE;
    }
    // The swap already released the buffer lock: a collection during this build records into
    // the new window, and a drain() that its finalizers call returns None. On failure the
    // drained window is discarded.
    return build_window(window_type, drain.window(), drain.skipped());
}

PyObject*
gc_pause_reset_after_fork(PyObject* /* module */, PyObject* /* unused */) noexcept
{
    // Plain store: the forking thread is the only one in the child, so no holder survives.
    install_lock.reset();
    pause_tracker.reset_after_fork();
    Py_RETURN_NONE;
}

PyObject*
gc_pause_state(PyObject* /* module */, PyObject* /* unused */) noexcept
{
    const std::optional<gc_pause::Tracker::State> state = pause_tracker.read_state();
    if (!state) {
        PyErr_SetString(PyExc_RuntimeError, "the GC pause tracker stayed busy");
        return nullptr;
    }
    return build_state(*state);
}

int
gc_pause_exec(PyObject* module) noexcept
{
    ModuleState* state = module_state(module);
    state->window_type = PyStructSequence_NewType(&window_desc);
    if (state->window_type == nullptr || PyModule_AddType(module, state->window_type) < 0) {
        return -1;
    }

    if (gc_callback != nullptr || PyInterpreterState_Get() != PyInterpreterState_Main()) {
        return 0;
    }
    Owned key(gc_callbacks::new_generation_key());
    if (!key) {
        return -1;
    }
    PyObject* callback = PyCFunction_New(&callback_def, nullptr);
    if (callback == nullptr) {
        return -1;
    }
    generation_key = key.release();
    gc_callback = callback;
    return 0;
}

int
gc_pause_traverse(PyObject* module, visitproc visit, void* arg) noexcept
{
    ModuleState* state = module_state(module);
    if (state != nullptr) {
        Py_VISIT(state->window_type);
    }
    return 0;
}

int
gc_pause_clear(PyObject* module) noexcept
{
    ModuleState* state = module_state(module);
    if (state != nullptr) {
        Py_CLEAR(state->window_type);
    }
    return 0;
}

void
gc_pause_free(void* module) noexcept
{
    gc_pause_clear(static_cast<PyObject*>(module));
}

PyMethodDef module_methods[] = {
    { "start",
      gc_pause_start,
      METH_O,
      "Install the callback and begin an empty window. Pauses of at least threshold_ns become events; None keeps "
      "none." },
    { "stop", gc_pause_stop, METH_NOARGS, "Stop recording and remove the callback." },
    { "drain", gc_pause_drain, METH_NOARGS, "Return the current Window and begin a new one, or None during a drain." },
    { "reset_after_fork", gc_pause_reset_after_fork, METH_NOARGS, "Reset the tracker in a fork child." },
    { "_state", gc_pause_state, METH_NOARGS, "The tracker's flags and current window, for tests and debug logs." },
    { nullptr, nullptr, 0, nullptr },
};

PyModuleDef_Slot module_slots[] = {
    { Py_mod_exec, reinterpret_cast<void*>(gc_pause_exec) },
#if PY_VERSION_HEX >= 0x030d0000
    { Py_mod_gil, Py_MOD_GIL_NOT_USED },
#endif
    { 0, nullptr },
};

PyModuleDef module_def = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "_gc_pause",
    .m_doc = "Garbage collection pause times from a native gc.callbacks entry.",
    .m_size = sizeof(ModuleState),
    .m_methods = module_methods,
    .m_slots = module_slots,
    .m_traverse = gc_pause_traverse,
    .m_clear = gc_pause_clear,
    .m_free = gc_pause_free,
};

} // namespace

PyMODINIT_FUNC
PyInit__gc_pause(void) // NOLINT(bugprone-reserved-identifier)
{
    return PyModuleDef_Init(&module_def);
}
