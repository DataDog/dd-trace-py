#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include "structmember.h"

#include <cstring>
#include <stddef.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <memory>
#include <mutex>
#include <new>
#include <thread>
#include <vector>

// Platform-specific includes for thread naming
#if defined(__linux__)
#include <pthread.h>
#elif defined(__APPLE__)
#include <pthread.h>
#elif defined(_WIN32)
#include <windows.h>
#elif defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__)
#include <pthread.h>
#include <pthread_np.h>
#endif

#if PY_VERSION_HEX >= 0x30d0000
#define py_is_finalizing Py_IsFinalizing
#else
#define py_is_finalizing _Py_IsFinalizing
#endif

// Forward declaration: PeriodicThread is defined later in this file.
typedef struct periodic_thread PeriodicThread;

// Forward declarations for module callbacks defined later in this file.
static PyObject*
_threads_at_exit(PyObject* module, PyObject* args);
static PyObject*
_threads_join_exited_threads(PyObject* module, PyObject* args);
static int
_threads_exec(PyObject* module);
static int
_threads_traverse(PyObject* module, visitproc visit, void* arg);
static int
_threads_clear(PyObject* module);
static void
_threads_free(void* module);

// Module name for PyImport_GetModule, taken from the module's __name__ (the
// name it was imported under), so the source doesn't depend on where the
// module lives: ddtrace.internal.native._threads here, _ddtrace_native._threads
// once it ships in ddtrace-native. Written once in _threads_exec before any
// PeriodicThread can be created; read-only thereafter (safe for free-threaded
// mode: the import lock provides the happens-before guarantee).
// NOTE: This is a process-global, so a second sub-interpreter reuses the string
// object created by the first — technically incorrect for isolated
// sub-interpreters (Python 3.12+). Safe in practice because the reference is
// never released and PyImport_GetModule compares by content, but the proper fix
// is a heap-type refactor using PyType_FromModuleAndSpec +
// PyType_GetModuleByDef, which gives each method direct access to its module
// state without any global lookup.
static PyObject* _threads_module_name = NULL;

struct module_state
{
    // At-exit barrier to avoid making Python VM calls during or after shutdown.
    // Set by the atexit handler after stopping threads, giving an extra
    // safety net before py_is_finalizing() is set by the VM.
    std::atomic<bool> at_exit{ false };

    // Mapping of active periodic thread IDs to their PeriodicThread objects.
    PyObject* periodic_threads{ nullptr };

    // Sentinel returned by a periodic target to request a clean stop of the
    // loop without error. Checked by PeriodicThread__periodic after each call.
    PyObject* PERIODIC_STOP{ nullptr };

    inline bool is_finalizing() const noexcept
    {
        // Our atexit handler fires first (stopping threads before VM sets its
        // finalizing flag). The at_exit barrier is set as extra assurance.
        // The py_is_finalizing macro is a fallback for cases where the atexit
        // handler never ran (e.g. uWSGI --skip-atexit).
        return at_exit.load(std::memory_order_acquire) || py_is_finalizing();
    }
};

// ----------------------------------------------------------------------------
static PyMethodDef _threads_methods[] = {
    { "_at_exit", _threads_at_exit, METH_NOARGS, "Signal that Python is exiting" },
    { "_join_exited_threads",
      _threads_join_exited_threads,
      METH_NOARGS,
      "Wait until every stopped periodic thread has exited at the OS level" },
    { NULL, NULL, 0, NULL } /* Sentinel */
};

// ----------------------------------------------------------------------------
static PyModuleDef_Slot _threads_slots[] = {
    { Py_mod_exec, (void*)_threads_exec },
#if PY_VERSION_HEX >= 0x030d0000
    // Declare that this module is safe to use without the GIL (free-threaded).
    { Py_mod_gil, Py_MOD_GIL_NOT_USED },
#endif
    { 0, NULL },
};

// ----------------------------------------------------------------------------
static struct PyModuleDef threadsmodule = {
    PyModuleDef_HEAD_INIT,
    "_threads",           /* name of module */
    NULL,                 /* module documentation, may be NULL */
    sizeof(module_state), /* size of per-interpreter state of the module */
    _threads_methods,
    _threads_slots,    /* m_slots */
    _threads_traverse, /* m_traverse */
    _threads_clear,    /* m_clear */
    _threads_free,     /* m_free */
};

// ----------------------------------------------------------------------------
/**
 * Truncate thread names with format "module.path:ClassName".
 * Prioritizes keeping the part after the colon (class name) as it's more useful.
 */
static void
truncate_at_class_name(char* dest, size_t dest_size, const char* name)
{
    size_t name_len = strlen(name);

    // If the name fits, just copy it
    if (name_len < dest_size) {
        strncpy(dest, name, dest_size - 1);
        dest[dest_size - 1] = '\0';
        return;
    }

    // Look for a colon separator (e.g., "some.module:SomeThreadSubclass")
    const char* colon = strchr(name, ':');
    if (colon != NULL) {
        // Skip the colon to get the class name part
        const char* class_name = colon + 1;
        size_t class_name_len = strlen(class_name);

        // If the class name fits, use it; otherwise truncate it
        if (class_name_len < dest_size) {
            strncpy(dest, class_name, dest_size - 1);
            dest[dest_size - 1] = '\0';
        } else {
            strncpy(dest, class_name, dest_size - 1);
            dest[dest_size - 1] = '\0';
        }
    } else {
        // No colon found, just truncate from the start
        strncpy(dest, name, dest_size - 1);
        dest[dest_size - 1] = '\0';
    }
}

// ----------------------------------------------------------------------------
/**
 * Set the native thread name for the current thread.
 * This is a cross-platform utility that handles platform-specific APIs.
 */
static void
set_native_thread_name(PyObject* name_obj)
{
    if (name_obj == Py_None || name_obj == NULL) {
        return;
    }

    // Extract the thread name as a UTF-8 C string
    const char* name = PyUnicode_AsUTF8(name_obj);
    if (name == NULL) {
        PyErr_Clear(); // Clear any error and continue without setting the name
        return;
    }

#if defined(__linux__)
    // Linux: pthread_setname_np with thread handle and name (max 15 chars + null terminator)
    char truncated_name[16];
    truncate_at_class_name(truncated_name, sizeof(truncated_name), name);
    pthread_setname_np(pthread_self(), truncated_name);

#elif defined(__APPLE__)
    // macOS: pthread_setname_np with just the name (applies to current thread)
    // macOS has a longer limit but we'll still truncate for safety
    char truncated_name[64];
    truncate_at_class_name(truncated_name, sizeof(truncated_name), name);
    pthread_setname_np(truncated_name);

#elif defined(_WIN32)
    // Windows 10+: SetThreadDescription (no length limit in practice)
    // Convert UTF-8 to wide string
    int wlen = MultiByteToWideChar(CP_UTF8, 0, name, -1, NULL, 0);
    if (wlen > 0) {
        wchar_t* wname = (wchar_t*)malloc(wlen * sizeof(wchar_t));
        if (wname != NULL) {
            MultiByteToWideChar(CP_UTF8, 0, name, -1, wname, wlen);
            SetThreadDescription(GetCurrentThread(), wname);
            free(wname);
        }
    }

#elif defined(__FreeBSD__)
    // FreeBSD: pthread_set_name_np (no documented length limit, but use truncation for safety)
    char truncated_name[64];
    truncate_at_class_name(truncated_name, sizeof(truncated_name), name);
    pthread_set_name_np(pthread_self(), truncated_name);

#elif defined(__OpenBSD__)
    // OpenBSD: pthread_setname_np with just the name (similar limits to Linux)
    char truncated_name[32];
    truncate_at_class_name(truncated_name, sizeof(truncated_name), name);
    pthread_setname_np(pthread_self(), truncated_name);

#elif defined(__NetBSD__)
    // NetBSD: pthread_setname_np with format string
    char truncated_name[32];
    truncate_at_class_name(truncated_name, sizeof(truncated_name), name);
    pthread_setname_np(pthread_self(), "%s", (void*)truncated_name);

#else
    // Unsupported platform: do nothing
    (void)name; // Suppress unused variable warning
#endif
}

// ----------------------------------------------------------------------------
/**
 * Ensure that the GIL is held.
 */
class GILGuard
{
  public:
    inline GILGuard(module_state* state)
      : _mstate(state)
    {
        if (!_mstate->is_finalizing()) {
            _gil_state = PyGILState_Ensure();
            _acquired = true;
        }
    }
    inline ~GILGuard()
    {
        if (!_acquired || _mstate->is_finalizing() || !PyGILState_Check())
            return;

#if PY_VERSION_HEX < 0x030D0000
        // Work around CPython GH-119585, which was not fixed on 3.9-3.11.
        // A cp312 wheel must also apply the workaround to the entire 3.12 ABI
        // because a wheel built on 3.12.4+ can run on affected 3.12.0-3.12.3.
        // Mirror the fixed CPython 3.12.4 release sequence by clearing the
        // complete state, including its context, while gilstate_counter is
        // still nonzero.
        PyThreadState* tstate = PyThreadState_Get();
        // An auto-created state has counter 1 here. PyGILState_Ensure raises a
        // pre-existing state's initial counter from 1 to at least 2, so it must
        // use the normal release path below instead of being deleted.
        if (_gil_state == PyGILState_UNLOCKED && tstate->gilstate_counter == 1) {
            PyThreadState_Clear(tstate);
            --tstate->gilstate_counter;
            PyThreadState_DeleteCurrent();
            return;
        }
#endif

        PyGILState_Release(_gil_state);
    }

    GILGuard(const GILGuard&) = delete;
    GILGuard& operator=(const GILGuard&) = delete;
    GILGuard(GILGuard&&) = delete;
    GILGuard& operator=(GILGuard&&) = delete;

  private:
    module_state* _mstate;
    PyGILState_STATE _gil_state{ PyGILState_UNLOCKED };
    bool _acquired{ false };
};

// ----------------------------------------------------------------------------
/**
 * Release the GIL to allow other threads to run.
 */
class AllowThreads
{
  public:
    inline AllowThreads(module_state* state)
      : _mstate(state)
    {
        if (!_mstate->is_finalizing())
            _thread_state = PyEval_SaveThread();
    }
    inline ~AllowThreads()
    {
        // Only restore if we actually saved: _thread_state is non-null iff
        // is_finalizing() was false when the constructor ran.
        if (_thread_state != nullptr && !_mstate->is_finalizing())
            PyEval_RestoreThread(_thread_state);
    }

    AllowThreads(const AllowThreads&) = delete;
    AllowThreads& operator=(const AllowThreads&) = delete;
    AllowThreads(AllowThreads&&) = delete;
    AllowThreads& operator=(AllowThreads&&) = delete;

  private:
    module_state* _mstate;
    PyThreadState* _thread_state{ nullptr };
};

// ----------------------------------------------------------------------------
class PyRef
{
  public:
    inline PyRef(PyObject* obj, module_state* state)
      : _obj(obj)
      , _mstate(state)
    {
        Py_INCREF(_obj);
    }
    // Move transfers ownership: the source is disarmed (its _obj is set to
    // nullptr) so only the new instance calls Py_DECREF on destruction.
    inline PyRef(PyRef&& other) noexcept
      : _obj(other._obj)
      , _mstate(other._mstate)
    {
        other._obj = nullptr;
    }
    // Copying is deleted: a shallow copy would produce two PyRef instances
    // sharing the same _obj pointer, both of which would call Py_DECREF on
    // destruction, resulting in a double-decrement (use-after-free).
    PyRef(const PyRef&) = delete;
    PyRef& operator=(const PyRef&) = delete;
    inline ~PyRef() { reset(); }
    inline void reset()
    {
        PyObject* obj = _obj;
        _obj = nullptr;
        // Avoid calling Py_DECREF during finalization as the thread state
        // may be NULL, causing crashes in Python 3.14+ where _Py_Dealloc
        // dereferences tstate immediately.
        if (obj != nullptr && !_mstate->is_finalizing())
            Py_DECREF(obj);
    }

  private:
    PyObject* _obj;
    module_state* _mstate;
};

// Reasons associated with the _request wake channel.
static constexpr unsigned char REQUEST_REASON_NONE = 0;
static constexpr unsigned char REQUEST_REASON_AWAKE = 1 << 0;
static constexpr unsigned char REQUEST_REASON_STOP = 1 << 1;
static constexpr unsigned char REQUEST_REASON_FORK_STOP = 1 << 2;

// ----------------------------------------------------------------------------
class Event
{
  public:
    void set(unsigned char reasons = REQUEST_REASON_AWAKE)
    {
        std::lock_guard<std::mutex> lock(_mutex);

        unsigned char old_reasons = _reasons;
        _reasons |= reasons;

        if (old_reasons == _reasons)
            return;

        _cond.notify_all();
    }

    void wait()
    {
        std::unique_lock<std::mutex> lock(_mutex);
        _cond.wait(lock, [this]() { return _reasons != REQUEST_REASON_NONE; });
    }

    bool wait(std::chrono::milliseconds timeout)
    {
        std::unique_lock<std::mutex> lock(_mutex);
        return _cond.wait_for(lock, timeout, [this]() { return _reasons != REQUEST_REASON_NONE; });
    }

    bool wait(std::chrono::time_point<std::chrono::steady_clock> until)
    {
        std::unique_lock<std::mutex> lock(_mutex);
        return _cond.wait_until(lock, until, [this]() { return _reasons != REQUEST_REASON_NONE; });
    }

    void clear()
    {
        std::lock_guard<std::mutex> lock(_mutex);
        _reasons = REQUEST_REASON_NONE;
    }

    void clear(unsigned char reasons)
    {
        std::lock_guard<std::mutex> lock(_mutex);
        _reasons &= static_cast<unsigned char>(~reasons);
    }

    unsigned char consume(unsigned char reasons)
    {
        std::lock_guard<std::mutex> lock(_mutex);

        unsigned char matched = _reasons & reasons;
        _reasons &= static_cast<unsigned char>(~reasons);

        return matched;
    }

    unsigned char consume_all()
    {
        std::lock_guard<std::mutex> lock(_mutex);

        unsigned char reasons = _reasons;
        _reasons = REQUEST_REASON_NONE;

        return reasons;
    }

  private:
    std::condition_variable _cond;
    std::mutex _mutex;
    unsigned char _reasons = REQUEST_REASON_NONE;
};

// ----------------------------------------------------------------------------
/**
 * Safely release a std::unique_ptr<std::thread>.
 *
 * std::thread's destructor calls std::terminate() if the thread is still
 * joinable. After a fork (or if an earlier start failed between construction
 * and detach), the inherited handle can reference an invalid pthread and
 * attempting to destroy it crashes the process. This helper detaches first
 * (if joinable) and falls back to leaking the handle via release() if
 * destruction or detach would throw.
 */
static inline void
safe_reset_thread(std::unique_ptr<std::thread>& thread_ptr) noexcept
{
    if (!thread_ptr)
        return;

    try {
        if (thread_ptr->joinable())
            thread_ptr->detach();
    } catch (...) {
        // Handle is invalid (e.g. inherited from fork parent). Leak the
        // std::thread object rather than crash the process.
        (void)thread_ptr.release();
        return;
    }

    try {
        thread_ptr.reset();
    } catch (...) {
        (void)thread_ptr.release();
    }
}

// ----------------------------------------------------------------------------
// OS threads whose worker has finished its work but that nobody has joined
// yet.
//
// A worker's Python side can be done while its OS thread is still exiting and
// running thread-local destructors. Some of those take process-wide locks, e.g.
// OpenSSL 3 write-locks its global thread-registration lock to remove the
// thread's cleanup handlers. A fork in that window gives the child the lock in
// its locked state, with no thread left to release it, and the child's first
// new thread that uses OpenSSL then waits on it forever. Each worker therefore
// moves its own handle here when it is done with its work, and the parent joins
// them all before forking, so that no thread of ours is still exiting at the
// fork.
//
// The handles are process-wide, like the threads, and shared by every
// interpreter. The container and its mutex are heap-allocated and never freed:
// destroying a joinable std::thread at process exit would call
// std::terminate(), and the child replaces the mutex, which another thread may
// have held at the fork.
struct ExitedThread
{
    std::thread thread;
    // Set by the worker once it no longer runs any Python code.
    std::shared_ptr<Event> stopped;
};

static std::mutex* exited_threads_mutex = new std::mutex();
static std::vector<ExitedThread>* exited_threads = new std::vector<ExitedThread>();

// Called by a worker on its own thread, with the GIL held. Detaches instead if
// the handle cannot be recorded, as the thread did before.
static inline void
record_exited_thread(std::thread& thread, const std::shared_ptr<Event>& stopped) noexcept
{
    try {
        std::lock_guard<std::mutex> lock(*exited_threads_mutex);
        // Reserve first: only this can throw, and it does before the handle
        // moves, so a failure never destroys a joinable std::thread.
        exited_threads->reserve(exited_threads->size() + 1);
        exited_threads->push_back(ExitedThread{ std::move(thread), stopped });
    } catch (...) {
        try {
            if (thread.joinable())
                thread.detach();
        } catch (...) {
            // The handle is no longer usable. Leak it rather than crash.
        }
    }
}

// Leak a handle that cannot be joined rather than crash, since destroying it
// while joinable would call std::terminate().
static inline void
leak_thread(std::thread& thread) noexcept
{
    if (new (std::nothrow) std::thread(std::move(thread)) == nullptr) {
        try {
            thread.detach();
        } catch (...) {
        }
    }
}

// Join the recorded threads, waiting for their OS-level exit. Must be called
// without the GIL. A worker records its handle while it still holds the GIL and
// then releases its last references, which can run finalizers. With
// only_stopped, threads still doing that are skipped and stay recorded, so that
// a caller holding a lock such a finalizer might take cannot deadlock. The
// before-fork path joins them all: join() already waits for those finalizers.
static inline void
join_exited_threads(bool only_stopped = false) noexcept
{
    std::vector<ExitedThread> threads;
    {
        std::lock_guard<std::mutex> lock(*exited_threads_mutex);
        if (!only_stopped) {
            threads.swap(*exited_threads);
        } else {
            // Move the stopped threads to the end with swaps, which, unlike
            // assigning to a joinable std::thread, never call std::terminate().
            auto pending = exited_threads->begin();
            for (auto it = exited_threads->begin(); it != exited_threads->end(); ++it) {
                if (!it->stopped->wait(std::chrono::milliseconds(0))) {
                    if (pending != it) {
                        std::swap(pending->thread, it->thread);
                        std::swap(pending->stopped, it->stopped);
                    }
                    ++pending;
                }
            }
            try {
                threads.reserve(exited_threads->end() - pending);
            } catch (...) {
                // Leave them recorded for the next call.
                return;
            }
            for (auto it = pending; it != exited_threads->end(); ++it)
                threads.push_back(std::move(*it));
            exited_threads->erase(pending, exited_threads->end());
        }
    }

    for (auto& exited : threads) {
        try {
            if (exited.thread.joinable() && exited.thread.get_id() != std::this_thread::get_id())
                exited.thread.join();
        } catch (...) {
            leak_thread(exited.thread);
        }
    }
}

#if !defined(_WIN32)
// Child side of the fork: the recorded threads belong to the parent and do not
// exist here, so their handles must never be joined. Leak them, and replace the
// mutex in case another parent thread held it at the fork. Only plain native
// state is touched, with no Python VM calls.
static void
exited_threads_after_fork_child()
{
    exited_threads_mutex = new std::mutex();
    exited_threads = new std::vector<ExitedThread>();
}
#endif

// ----------------------------------------------------------------------------
typedef struct periodic_thread
{
    PyObject_HEAD

      double interval;
    PyObject* name;
    PyObject* ident;

    PyObject* _target;
    PyObject* _on_shutdown;
    bool _no_wait_at_start;

    PyObject* _ddtrace_profiling_ignore;

    std::atomic<bool> _stopping;
    std::atomic<bool> _skip_shutdown;
    // Set once the worker stops other than for a fork or an error, so
    // _after_fork does not restart it.
    std::atomic<bool> _finished;

    module_state* _state;

    std::chrono::time_point<std::chrono::steady_clock> _next_call_time;

    std::unique_ptr<Event> _started;
    // _stopped uses shared_ptr so the lambda can capture a copy.
    // When PyRef's Py_DECREF drops the Python refcount to zero during thread
    // teardown, dealloc resets self->_stopped (decrementing the shared_ptr
    // refcount), but the lambda's captured copy keeps the Event alive until
    // stopped_event->set() completes.
    std::shared_ptr<Event> _stopped;
    std::unique_ptr<Event> _request;

    std::unique_ptr<std::mutex> _awake_mutex;
    // Guards all reads and writes of _thread. Held only for the check/assign/
    // detach sequence — never while blocking on _started or _stopped.
    std::unique_ptr<std::mutex> _thread_mutex;

    std::unique_ptr<std::thread> _thread;
} PeriodicThread;

// ----------------------------------------------------------------------------
static PyMemberDef PeriodicThread_members[] = {
    { "interval", T_DOUBLE, offsetof(PeriodicThread, interval), 0, "thread interval" },

    { "name", T_OBJECT_EX, offsetof(PeriodicThread, name), 0, "thread name" },
    { "ident", T_OBJECT_EX, offsetof(PeriodicThread, ident), 0, "thread ID" },
    { "no_wait_at_start", T_BOOL, offsetof(PeriodicThread, _no_wait_at_start), 0, "do not wait at start" },

    { "_ddtrace_profiling_ignore",
      T_OBJECT_EX,
      offsetof(PeriodicThread, _ddtrace_profiling_ignore),
      0,
      "whether to ignore the thread for profiling" },

    { NULL } /* Sentinel */
};

// ----------------------------------------------------------------------------
static int
PeriodicThread_traverse(PeriodicThread* self, visitproc visit, void* arg)
{
    Py_VISIT(self->name);
    Py_VISIT(self->ident);
    Py_VISIT(self->_target);
    Py_VISIT(self->_on_shutdown);
    Py_VISIT(self->_ddtrace_profiling_ignore);
    return 0;
}

// ----------------------------------------------------------------------------
static int
PeriodicThread_clear(PeriodicThread* self)
{
    Py_CLEAR(self->name);
    Py_CLEAR(self->ident);
    Py_CLEAR(self->_target);
    Py_CLEAR(self->_on_shutdown);
    Py_CLEAR(self->_ddtrace_profiling_ignore);
    return 0;
}

// ----------------------------------------------------------------------------
static int
PeriodicThread_init(PeriodicThread* self, PyObject* args, PyObject* kwargs)
{
    static const char* kwlist[] = { "interval", "target", "name", "on_shutdown", "no_wait_at_start", NULL };

    self->name = Py_None;
    self->_on_shutdown = Py_None;

    if (!PyArg_ParseTupleAndKeywords(args,
                                     kwargs,
                                     "dO|OOp",
                                     (char**)kwlist,
                                     &self->interval,
                                     &self->_target,
                                     &self->name,
                                     &self->_on_shutdown,
                                     &self->_no_wait_at_start))
        return -1;

    Py_INCREF(self->_target);
    Py_INCREF(self->name);
    Py_INCREF(self->_on_shutdown);

    Py_INCREF(Py_None);
    self->ident = Py_None;

    Py_INCREF(Py_True);
    self->_ddtrace_profiling_ignore = Py_True;

    self->_stopping = false;
    self->_skip_shutdown = false;
    self->_finished = false;

    // Look up this interpreter's module state. PyState_FindModule does not work
    // for multi-phase init modules (slots != NULL), so we use
    // PyImport_GetModule with the fully qualified name instead — each
    // sub-interpreter has its own sys.modules entry, so this still gives
    // per-interpreter state.
    PyObject* mod = PyImport_GetModule(_threads_module_name);
    if (mod == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "_threads module not initialized");
        return -1;
    }
    self->_state = (module_state*)PyModule_GetState(mod);
    Py_DECREF(mod);

    self->_started = std::make_unique<Event>();
    self->_stopped = std::make_shared<Event>();
    self->_request = std::make_unique<Event>();

    self->_awake_mutex = std::make_unique<std::mutex>();
    self->_thread_mutex = std::make_unique<std::mutex>();

    return 0;
}

// ----------------------------------------------------------------------------
// Call the periodic target and return its return value, or NULL on error
// (with the Python exception printed and cleared). The caller is responsible
// for Py_DECREF-ing the returned object.
static inline PyObject*
PeriodicThread__periodic(PeriodicThread* self)
{
    PyObject* result = PyObject_CallObject(self->_target, NULL);

    if (result == NULL)
        PyErr_Print();

    return result;
}

// ----------------------------------------------------------------------------
static inline void
PeriodicThread__on_shutdown(PeriodicThread* self)
{
    PyObject* result = PyObject_CallObject(self->_on_shutdown, NULL);

    if (result == NULL) {
        PyErr_Print();
    }

    Py_XDECREF(result);
}

// ----------------------------------------------------------------------------
// Internal helper: launches the thread after ensuring preconditions.
// If reset_next_call_time is true (normal start), _next_call_time is initialised
// to now + interval before starting; otherwise it is left untouched (important
// for cases where the thread is being restarted after a fork to preserve the
// existing next trigger time). If even_if_stopping is true, a stopping thread
// is started too, and then only runs on_shutdown.
static PyObject*
_PeriodicThread_do_start(PeriodicThread* self, bool reset_next_call_time = false, bool even_if_stopping = false)
{
    // Join the threads that have exited since the last fork or start, so that
    // a process that never forks does not keep their stacks around. Callers can
    // hold locks here (e.g. the fork lock), so skip the threads that can still
    // run Python code.
    {
        AllowThreads _(self->_state);

        join_exited_threads(true);
    }

    // PyRef is constructed before the lock — it only requires the
    // GIL (held here), not _thread_mutex. This keeps self alive across the
    // entire window between std::thread creation and the moment the lambda
    // acquires the GIL, during which the OS thread holds only a raw C pointer.
    // Without this, another Python thread could drop the last external reference
    // in that window, causing PeriodicThread_dealloc to fire, set
    // self->_started = nullptr, and crash the new thread at _started->set().
    //
    // Moving into the capture also handles the std::thread construction failure
    // case for free: if the constructor throws, the lambda is never created,
    // the local PyRef destructs on this thread (GIL held), and the refcount is
    // correctly restored.
    PyRef _self_ref((PyObject*)self, self->_state);

    {
        std::lock_guard<std::mutex> _lock(*self->_thread_mutex);

        if (self->_thread != nullptr) {
            PyErr_SetString(PyExc_RuntimeError, "Thread already started");
            return NULL;
        }

        if (self->_stopping && !even_if_stopping)
            Py_RETURN_NONE;

        if (reset_next_call_time)
            self->_next_call_time =
              std::chrono::steady_clock::now() + std::chrono::milliseconds((long long)(self->interval * 1000));

        // Capture _stopped as a shared_ptr before starting the thread. If PyRef's
        // Py_DECREF drops the last Python reference inside the thread (triggering
        // dealloc and resetting self->_stopped), this captured copy keeps the Event
        // alive until stopped_event->set() completes.
        std::shared_ptr<Event> stopped_event = self->_stopped;

        // Start the thread. std::thread's constructor calls pthread_create, which
        // can fail with EAGAIN (thread/resource limit reached) or ENOMEM, throwing
        // std::system_error. make_unique can also throw std::bad_alloc. We must
        // catch these here because C++ exceptions must not propagate across the
        // Python C API boundary. On failure the lambda (and its captured PyRef)
        // is destroyed during unwinding, which correctly decrements the refcount.
        try {
            self->_thread = std::make_unique<std::thread>([self, stopped_event, ref = std::move(_self_ref)]() mutable {
                module_state* state = self->_state;

                // DEV: GILGuard and PyRef are in an inner scope that exits BEFORE
                // stopped_event->set(). This ensures that all Python VM interactions
                // (Py_DECREF, PyGILState_Release) complete before the join() caller is
                // unblocked. The inner scope also allows PyRef::reset() to trigger
                // PeriodicThread_dealloc (if this thread held the last reference),
                // which is safe because stopped_event is a captured shared_ptr
                // independent of self's lifetime.
                {
                    GILGuard _gil(state);

                    // Move ref into this scope so PyRef::reset() can release it while
                    // the GIL is still held, before stopped_event->set().
                    PyRef _ref = std::move(ref);

                    // Retrieve the thread ID
                    {
                        Py_DECREF(self->ident);
                        self->ident = PyLong_FromLong((long)PyThreadState_Get()->thread_id);

                        // Map the PeriodicThread object to its thread ID
                        if (PyDict_SetItem(state->periodic_threads, self->ident, (PyObject*)self) < 0)
                            PyErr_Print();
                    }

                    // Set the native thread name for better debugging and profiling
                    set_native_thread_name(self->name);

                    // Mark the thread as started from this point.
                    self->_started->set();

                    bool error = false;
                    // With no_wait_at_start, go from registering the thread to the
                    // first call without releasing the GIL. The before-fork and
                    // atexit hooks only stop threads registered in periodic_threads,
                    // and need the GIL to do so, so they cannot stop the thread
                    // between registration and the first call. A one-shot Thread
                    // that they find has therefore run its target, as the parent's
                    // restart logic assumes.
                    bool run_now = self->_no_wait_at_start;

                    while (!self->_stopping) {
                        if (!run_now) {
                            AllowThreads _(state);

                            if (self->_request->wait(self->_next_call_time)) {
                                if (self->_stopping) {
                                    // _stopping can be set by:
                                    // 1. pre-fork stop: preserve non-fork reasons (e.g. awake)
                                    //    so they survive restart;
                                    // 2. regular stop(): consume all pending reasons.
                                    const unsigned char stop_reasons =
                                      self->_request->consume(REQUEST_REASON_FORK_STOP | REQUEST_REASON_STOP);
                                    const bool has_fork_stop = (stop_reasons & REQUEST_REASON_FORK_STOP) != 0;
                                    if (!has_fork_stop)
                                        self->_request->consume_all();
                                    break;
                                }

                                // Request wakeup while running (awake).
                                // Timer wakeups are the wait(...) == false branch.
                                self->_request->consume_all();
                            }
                        }
                        run_now = false;

                        if (state->is_finalizing())
                            break;

                        {
                            PyObject* result = PeriodicThread__periodic(self);
                            if (result == NULL) {
                                // Error: target raised an exception.
                                error = true;
                                break;
                            }
                            // If the target returns PERIODIC_STOP, set _stopping so
                            // the while condition exits after this iteration.
                            if (self->_state->PERIODIC_STOP != nullptr && result == self->_state->PERIODIC_STOP)
                                self->_stopping = true;
                            Py_DECREF(result);
                        }

                        self->_next_call_time = std::chrono::steady_clock::now() +
                                                std::chrono::milliseconds((long long)(self->interval * 1000));
                    }

                    if (!state->is_finalizing()) {
                        // Run the shutdown callback if there was no error and we are not
                        // at Python shutdown.
                        if (!error && !self->_skip_shutdown) {
                            self->_finished = true;
                            if (self->_on_shutdown != Py_None)
                                PeriodicThread__on_shutdown(self);
                        }

                        // Remove the thread from the mapping of active threads.
                        if (PyDict_DelItem(state->periodic_threads, self->ident) < 0)
                            PyErr_Print();
                    }

                    // Hand our own OS handle over to the exited threads, so the
                    // parent of a fork joins it first (see exited_threads).
                    // This happens before stopped_event->set(), so a join() that
                    // returns finds the handle there. The starter assigned
                    // _thread while holding the GIL, which we have since
                    // acquired, so it refers to this thread unless a later start
                    // replaced it. self is still alive: we hold _ref.
                    {
                        std::lock_guard<std::mutex> _lock(*self->_thread_mutex);
                        if (self->_thread != nullptr && self->_thread->get_id() == std::this_thread::get_id())
                            record_exited_thread(*self->_thread, stopped_event);
                    }

                    // Release the worker's Python reference before GILGuard
                    // clears the thread state so values added by its deallocator
                    // are included in that clear.
                    _ref.reset();

                    // Inner scope ends here. GILGuard::~GILGuard clears and deletes
                    // the worker's thread state, then releases the GIL.
                }

                // All Python VM interactions are done. Signal that the thread has
                // stopped. join() waits on this event. The OS thread may still be
                // exiting after it: join_exited_threads() waits for that.
                // DEV: The thread might have been destructed at this point, so we have
                // to interact with the stopped_event directly instead of self->_stopped
                // to avoid potential use-after-free of self.
                stopped_event->set();
            });
        } catch (const std::system_error& e) {
            // pthread_create failed. Typical code is EAGAIN (insufficient resources
            // or thread limit reached) or ENOMEM. Surface as OSError so the Python
            // caller can log and continue without the thread running.
            PyErr_Format(PyExc_OSError, "failed to start periodic thread: %s", e.what());
            return NULL;
        } catch (const std::exception& e) {
            PyErr_Format(PyExc_RuntimeError, "failed to start periodic thread: %s", e.what());
            return NULL;
        }

        // The thread is not detached. It moves its own handle to the exited
        // threads when its Python side is done, and the handle is joined from
        // there: before the next fork, or before the next thread starts.

    } // _thread_mutex released here — before blocking on _started.

    // Wait for the thread to start. Outside the lock: the new thread sets
    // _started while we wait, so holding _thread_mutex here would deadlock.
    {
        AllowThreads _(self->_state);

        self->_started->wait();
    }

    Py_RETURN_NONE;
}

// ----------------------------------------------------------------------------
static PyObject*
PeriodicThread_start(PeriodicThread* self, PyObject* Py_UNUSED(args))
{
    return _PeriodicThread_do_start(self, true);
}

// ----------------------------------------------------------------------------
// Request a run of the target as soon as possible and return without waiting
// for it.
//
// NOTE: awake() must never block. It can be called in-line with user code from
// instrumentation. This poses a risk if any of the application threads fork.
// Requests coalesce: any number of awake() calls before the worker wakes up
// result in a single run. A request made before start(), or while the thread is
// paused for a fork, is served once the worker (re)starts. After a permanent
// stop it is a no-op.
static PyObject*
PeriodicThread_awake(PeriodicThread* self, PyObject* Py_UNUSED(args))
{
    // Publish the request under _awake_mutex. stop() and _before_fork() set
    // _stopping and their stop reason under the same mutex, so the worker
    // never sees our AWAKE between those two writes, where it would consume it
    // as part of the stop (and lose it across a fork pause). Every critical
    // section on _awake_mutex runs with the GIL held and never releases it, so
    // only the GIL holder can own the mutex, and no thread can still own it in
    // a forked child.
    std::lock_guard<std::mutex> lock(*self->_awake_mutex);

    if (!(self->_stopping && !self->_skip_shutdown))
        self->_request->set(REQUEST_REASON_AWAKE);

    Py_RETURN_NONE;
}

// ----------------------------------------------------------------------------
static PyObject*
PeriodicThread_stop(PeriodicThread* self, PyObject* Py_UNUSED(args))
{
    {
        std::lock_guard<std::mutex> _lock(*self->_thread_mutex);
        if (self->_thread == nullptr) {
            PyErr_SetString(PyExc_RuntimeError, "Thread not started");
            return NULL;
        }
    }

    // Publish _stopping and the STOP reason atomically with respect to awake()
    // (see PeriodicThread_awake).
    {
        std::lock_guard<std::mutex> lock(*self->_awake_mutex);

        self->_stopping = true;
        self->_request->set(REQUEST_REASON_STOP);
    }

    Py_RETURN_NONE;
}

// ----------------------------------------------------------------------------
static PyObject*
PeriodicThread_is_started(PeriodicThread* self, PyObject* Py_UNUSED(args))
{
    std::lock_guard<std::mutex> _lock(*self->_thread_mutex);
    return PyBool_FromLong(self->_thread != nullptr);
}

// ----------------------------------------------------------------------------
static PyObject*
PeriodicThread_join(PeriodicThread* self, PyObject* args, PyObject* kwargs)
{
    {
        std::lock_guard<std::mutex> _lock(*self->_thread_mutex);
        if (self->_thread == nullptr) {
            PyErr_SetString(PyExc_RuntimeError, "Periodic thread not started");
            return NULL;
        }
        if (self->_thread->get_id() == std::this_thread::get_id()) {
            PyErr_SetString(PyExc_RuntimeError, "Cannot join the current periodic thread");
            return NULL;
        }
    }

    PyObject* timeout = Py_None;

    // CPython passes kwargs = NULL when the caller uses only positional
    // arguments. The previous guard skipped parsing in that case, silently
    // dropping the timeout: join(0.1) fell through to the Py_None branch and
    // waited forever. PyArg_ParseTupleAndKeywords accepts kwargs == NULL, so
    // we only need args to be non-NULL to attempt parsing.
    if (args != NULL) {
        static const char* argnames[] = { "timeout", NULL };
        if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|O", (char**)argnames, &timeout))
            return NULL;
    }

    // _stopped is set only after all Python VM interactions complete (GIL
    // release, Py_DECREF), so waiting on it is sufficient for the Python side
    // of the teardown. The OS thread can still be exiting; the before-fork hook
    // waits for that with _join_exited_threads().
    if (timeout == Py_None) {
        AllowThreads _(self->_state);

        self->_stopped->wait();
    } else {
        double timeout_value = 0.0;

        if (PyFloat_Check(timeout)) {
            timeout_value = PyFloat_AsDouble(timeout);
        } else if (PyLong_Check(timeout)) {
            timeout_value = PyLong_AsDouble(timeout);
        } else {
            PyErr_SetString(PyExc_TypeError, "timeout must be a float or an int");
            return NULL;
        }

        AllowThreads _(self->_state);

        auto interval = std::chrono::milliseconds((long long)(timeout_value * 1000));

        self->_stopped->wait(interval);
    }

    Py_RETURN_NONE;
}

// ----------------------------------------------------------------------------
static PyObject*
PeriodicThread__after_fork(PeriodicThread* self, PyObject* args, PyObject* kwargs)
{
    // The parent process passes force=True to this method to override
    // __autorestart__ and always restart the thread. The parent must restore
    // every thread that was running before the fork, regardless of the
    // autorestart preference (which only governs the child). The default
    // force=False preserves the existing child-side behaviour: threads with
    // __autorestart__ = False are cleaned up but not restarted.
    int force = 0;
    static const char* kwlist[] = { "force", NULL };
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|p", (char**)kwlist, &force))
        return NULL;

    // Check the __autorestart__ attribute (class or instance). Subclasses and
    // instances can set __autorestart__ = False to opt out of automatic
    // restart after fork in the child. When force=True (parent path) this
    // check is skipped and the thread is always restarted.
    bool should_restart = static_cast<bool>(force);
    if (!should_restart) {
        PyObject* autorestart = PyObject_GetAttrString((PyObject*)self, "__autorestart__");
        if (autorestart != NULL) {
            should_restart = (PyObject_IsTrue(autorestart) == 1);
            Py_DECREF(autorestart);
        } else {
            PyErr_Clear();
        }
    }

    // A worker that was already stopping when the fork joined it, e.g. running
    // on_shutdown after a stop() during periodic(), has finished. Do not restart it.
    const bool finished = self->_finished;
    if (finished)
        should_restart = false;

    // Always reset fork-specific state regardless of restart decision.
    {
        // Otherwise, a pending STOP request means stop() was called while the
        // thread was paused for the fork, e.g. by an atexit hook before
        // ThreadRestartTimer fired. Keep such a thread stopping so it does not
        // resume periodic().
        std::lock_guard<std::mutex> lock(*self->_awake_mutex);
        const bool stop_requested = self->_request->consume(REQUEST_REASON_STOP) != 0;
        self->_stopping = finished || stop_requested;
    }
    self->_skip_shutdown = false;
    // During prefork, _before_fork() sets REQUEST_REASON_FORK_STOP to wake
    // the thread promptly. Clear it so it does not trigger a spurious
    // periodic() call after restart (or linger in the no-restart case).
    self->_request->clear(REQUEST_REASON_FORK_STOP);

    // A worker that stopped for the fork moved its handle to the exited
    // threads, so the handle left here is not joinable.

    if (should_restart) {
        // Just release the handle. Use safe_reset_thread so we never crash if
        // it is still joinable, e.g. in a child forked while the worker was
        // still running, without the before-fork hooks.
        {
            std::lock_guard<std::mutex> _lock(*self->_thread_mutex);
            safe_reset_thread(self->_thread);
        } // release before _PeriodicThread_do_start, which re-acquires.

        self->_started->clear();
        self->_stopped->clear();

        // Use _PeriodicThread_do_start instead of PeriodicThread_start to
        // preserve _next_call_time from before the fork. This ensures that
        // a restarted thread fires at the same time it would have without
        // the fork, rather than being pushed back by a full interval. A
        // stopping thread is started too, so that it runs on_shutdown as
        // stop() would have, and join() returns once it has.
        PyObject* started = _PeriodicThread_do_start(self, false, true);
        if (started == NULL)
            return NULL;
        Py_DECREF(started);
    }

    Py_RETURN_NONE;
}

// ----------------------------------------------------------------------------
static PyObject*
PeriodicThread__before_fork(PeriodicThread* self, PyObject* Py_UNUSED(args))
{
    self->_skip_shutdown = true;

    // Synchronize with awake() so there is no window where _stopping is visible
    // before the fork-stop wake reason is published.
    {
        std::lock_guard<std::mutex> lock(*self->_awake_mutex);

        // Equivalent to PeriodicThread_stop(), with an explicit fork-stop
        // reason. Keep this order so the worker cannot consume fork-stop as a
        // normal wakeup.
        self->_stopping = true;
        self->_request->set(REQUEST_REASON_FORK_STOP);
    }

    Py_RETURN_NONE;
}

// ----------------------------------------------------------------------------
static void
PeriodicThread_dealloc(PeriodicThread* self)
{
    PyObject_GC_UnTrack(self);

    if (self->_state != nullptr && self->_state->is_finalizing()) {
        // Do nothing. We are about to terminate and release resources anyway.
        return;
    }

    // DEV: With the current design, this dealloc can be triggered by the
    // periodic thread itself: PyRef (in the inner lambda scope) calls
    // Py_DECREF(self) while the GIL is still held by GILGuard. If refcount
    // hits zero, we arrive here from within the thread. This is safe because:
    //
    // 1. The GIL is held (GILGuard is still alive), so Py_XDECREF is safe.
    // 2. The thread moved its handle to the exited threads before releasing
    //    its reference, so destroying _thread (non-joinable std::thread) is a
    //    no-op regardless of which thread calls it.
    // 3. After dealloc returns, the lambda only tears down its current thread
    //    state and calls stopped_event->set() — it never accesses self again.
    // 4. GILGuard::~GILGuard (which runs after PyRef::~PyRef) only accesses
    //    its own _mstate copy and the current thread state, not self.
    //
    // Full cleanup is therefore correct in all cases;

    // The OS thread removes itself from periodic_threads at exit (see thread
    // lambda below); a blind delete here by recycled ident would evict a live
    // replacement worker and deadlock any fork child that joins it.

    PeriodicThread_clear(self);

    // A worker moves its handle to the exited threads before releasing its
    // reference, so joinable() is false here and no OS call is needed. Use
    // safe_reset_thread to guard against the edge case where the handle is
    // still joinable (e.g. inherited from a fork) — we must never crash inside
    // tp_dealloc.
    safe_reset_thread(self->_thread);

    self->_started = nullptr;
    self->_stopped = nullptr;
    self->_request = nullptr;

    self->_awake_mutex = nullptr;
    self->_thread_mutex = nullptr;

    Py_TYPE(self)->tp_free((PyObject*)self);
}

// ----------------------------------------------------------------------------
static PyMethodDef PeriodicThread_methods[] = {
    { "start", (PyCFunction)PeriodicThread_start, METH_NOARGS, "Start the thread" },
    { "awake", (PyCFunction)PeriodicThread_awake, METH_NOARGS, "Awake the thread" },
    { "stop", (PyCFunction)PeriodicThread_stop, METH_NOARGS, "Stop the thread" },
    { "join", (PyCFunction)PeriodicThread_join, METH_VARARGS | METH_KEYWORDS, "Join the thread" },
    { "is_started", (PyCFunction)PeriodicThread_is_started, METH_NOARGS, "Return True if the thread was started" },
    /* Private */
    { "_after_fork",
      (PyCFunction)(void*)PeriodicThread__after_fork,
      METH_VARARGS | METH_KEYWORDS,
      "Refresh the thread after fork" },
    { "_before_fork", (PyCFunction)PeriodicThread__before_fork, METH_NOARGS, "Prepare the thread for fork" },
    { NULL, NULL, 0, NULL } /* Sentinel */
};

// ----------------------------------------------------------------------------
static PyTypeObject PeriodicThreadType = {
    .ob_base = PyVarObject_HEAD_INIT(NULL, 0).tp_name = "_threads.PeriodicThread", // Qualified in _threads_exec
    .tp_basicsize = sizeof(PeriodicThread),
    .tp_itemsize = 0,
    .tp_dealloc = (destructor)PeriodicThread_dealloc,
    .tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE | Py_TPFLAGS_HAVE_GC,
    .tp_doc = PyDoc_STR("Native thread calling a Python function periodically"),
    .tp_traverse = (traverseproc)PeriodicThread_traverse,
    .tp_clear = (inquiry)PeriodicThread_clear,
    .tp_methods = PeriodicThread_methods,
    .tp_members = PeriodicThread_members,
    .tp_init = (initproc)PeriodicThread_init,
    .tp_alloc = PyType_GenericAlloc,
    .tp_new = PyType_GenericNew,
    .tp_free = PyObject_GC_Del,
};

// ----------------------------------------------------------------------------
/**
 * Module-level atexit handler: sets the at_exit flag so all threads stop making
 * Python VM calls.
 */
static PyObject*
_threads_at_exit(PyObject* module, PyObject* Py_UNUSED(args))
{
    module_state* state = (module_state*)PyModule_GetState(module);

    // Stop and join all running periodic threads. We snapshot the values first
    // to avoid mutation of the dict during iteration (threads remove themselves
    // from periodic_threads when they stop).
    if (state != nullptr && state->periodic_threads != NULL) {
        PyObject* threads = PyDict_Values(state->periodic_threads);
        if (threads != NULL) {
            Py_ssize_t n = PyList_Size(threads);

            // Send the stop signal to all threads.
            for (Py_ssize_t i = 0; i < n; i++) {
                PyObject* thread = PyList_GET_ITEM(threads, i);
                if (thread == NULL) {
                    PyErr_SetString(PyExc_RuntimeError, "Failed to get periodic thread from state");
                    break;
                }
                PyObject* result = PeriodicThread_stop((PeriodicThread*)thread, NULL);
                if (result == NULL)
                    PyErr_Clear();
                else
                    Py_DECREF(result);
            }

            // Join all threads.
            for (Py_ssize_t i = 0; i < n; i++) {
                PyObject* thread = PyList_GET_ITEM(threads, i);
                if (thread == NULL) {
                    PyErr_SetString(PyExc_RuntimeError, "Failed to get periodic thread from state");
                    break;
                }
                PyObject* result = PeriodicThread_join((PeriodicThread*)thread, NULL, NULL);
                if (result == NULL)
                    PyErr_Clear();
                else
                    Py_DECREF(result);
            }

            Py_DECREF(threads);
        }
    }

    // Set the at_exit flag so that threads stop making Python VM calls. We do
    // this after we have stopped all threads to avoid potential deadlocks where
    // a thread has acquired the GIL but not released it because the VM shuts
    // down in the middle of its work.
    if (state != nullptr)
        state->at_exit.store(true, std::memory_order_release);

    Py_RETURN_NONE;
}

// ----------------------------------------------------------------------------
/**
 * Wait until every periodic thread that has stopped has also exited at the OS
 * level. The parent calls this before forking, after joining the threads it
 * stopped, so that none of them is still running thread-local destructors
 * that hold process-wide locks at the fork.
 */
static PyObject*
_threads_join_exited_threads(PyObject* module, PyObject* Py_UNUSED(args))
{
    module_state* state = (module_state*)PyModule_GetState(module);
    if (state == nullptr) {
        join_exited_threads();
        Py_RETURN_NONE;
    }

    AllowThreads _(state);

    join_exited_threads();

    Py_RETURN_NONE;
}

// ----------------------------------------------------------------------------
static int
_threads_traverse(PyObject* module, visitproc visit, void* arg)
{
    module_state* state = (module_state*)PyModule_GetState(module);
    if (state != nullptr) {
        Py_VISIT(state->periodic_threads);
        Py_VISIT(state->PERIODIC_STOP);
    }
    return 0;
}

// ----------------------------------------------------------------------------
static int
_threads_clear(PyObject* module)
{
    module_state* state = (module_state*)PyModule_GetState(module);
    if (state != nullptr) {
        Py_CLEAR(state->periodic_threads);
        Py_CLEAR(state->PERIODIC_STOP);
    }
    return 0;
}

// ----------------------------------------------------------------------------
static void
_threads_free(void* module)
{
    _threads_clear((PyObject*)module);
}

// ----------------------------------------------------------------------------
// Module exec function: runs once per interpreter after the module object is
// created. Replaces the old single-phase init body; returning -1 signals error.
static int
_threads_exec(PyObject* m)
{
    // Name the type after the module, like the module-state lookup, so its __module__ follows the
    // module without a compile-time setting. A ready static type is shared by every interpreter,
    // so this runs once, before PyType_Ready; the name is never freed since the type outlives
    // every module object.
    if (!(PeriodicThreadType.tp_flags & Py_TPFLAGS_READY)) {
        const char* module_name = PyModule_GetName(m);
        if (module_name == NULL)
            return -1;
        static const char suffix[] = ".PeriodicThread";
        size_t module_name_len = strlen(module_name);
        char* type_name = (char*)PyMem_RawMalloc(module_name_len + sizeof(suffix));
        if (type_name == NULL) {
            PyErr_NoMemory();
            return -1;
        }
        memcpy(type_name, module_name, module_name_len);
        memcpy(type_name + module_name_len, suffix, sizeof(suffix));
        PeriodicThreadType.tp_name = type_name;
    }

    if (PyType_Ready(&PeriodicThreadType) < 0)
        return -1;

#if !defined(_WIN32)
    // Once per process, whatever the number of interpreters, like the exited
    // threads it resets.
    static std::once_flag atfork_registered;
    static int atfork_result = 0;
    std::call_once(atfork_registered,
                   []() { atfork_result = pthread_atfork(NULL, NULL, exited_threads_after_fork_child); });
    if (atfork_result != 0) {
        PyErr_Format(PyExc_OSError, "failed to register the periodic thread fork handler: %s", strerror(atfork_result));
        return -1;
    }
#endif

    // Initialize module state (placement new for std::atomic + PyObject* members).
    module_state* state = (module_state*)PyModule_GetState(m);
    new (state) module_state();

    if (_threads_module_name == NULL) {
        _threads_module_name = PyModule_GetNameObject(m);
        if (_threads_module_name == NULL)
            return -1;
    }

    state->periodic_threads = PyDict_New();
    if (state->periodic_threads == NULL)
        return -1;

    // Register the atexit hook — the sole writer of module_state::at_exit.
    {
        PyObject* atexit_mod = PyImport_ImportModule("atexit");
        if (atexit_mod == NULL)
            return -1;
        PyObject* at_exit_fn = PyObject_GetAttrString(m, "_at_exit");
        if (at_exit_fn == NULL) {
            Py_DECREF(atexit_mod);
            return -1;
        }
        PyObject* res = PyObject_CallMethod(atexit_mod, "register", "O", at_exit_fn);
        Py_DECREF(at_exit_fn);
        Py_DECREF(atexit_mod);
        if (res == NULL)
            return -1;
        Py_DECREF(res);
    }

    Py_INCREF(&PeriodicThreadType);
    if (PyModule_AddObject(m, "PeriodicThread", (PyObject*)&PeriodicThreadType) < 0) {
        Py_DECREF(&PeriodicThreadType);
        return -1;
    }

    // PyModule_AddObject steals the reference on success; give it an extra
    // one so state->periodic_threads remains valid for the module's lifetime.
    Py_INCREF(state->periodic_threads);
    if (PyModule_AddObject(m, "periodic_threads", state->periodic_threads) < 0) {
        Py_DECREF(state->periodic_threads);
        return -1;
    }

    // Create the PERIODIC_STOP sentinel: a unique object that periodic
    // targets can return to request a clean one-shot stop of the loop.
    state->PERIODIC_STOP = PyObject_CallObject((PyObject*)&PyBaseObject_Type, NULL);
    if (state->PERIODIC_STOP == NULL)
        return -1;
    Py_INCREF(state->PERIODIC_STOP);
    if (PyModule_AddObject(m, "PERIODIC_STOP", state->PERIODIC_STOP) < 0) {
        Py_DECREF(state->PERIODIC_STOP);
        return -1;
    }

    return 0;
}

// ----------------------------------------------------------------------------
PyMODINIT_FUNC
PyInit__threads(void)
{
    return PyModuleDef_Init(&threadsmodule);
}
