#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <atomic>
#include <mutex>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>

#include "_memalloc_debug.h"
#include "_memalloc_heap.h"
#include "_memalloc_reentrant.h"
#include "_memalloc_tb.h"
#include "_pymacro.h"

// Ensure profile_state is initialized before creating Sample objects
#include "ddup_interface.hpp"

typedef struct
{
    /* The domain we are tracking */
    PyMemAllocatorDomain domain;
    /* The maximum number of frames collected in stack traces */
    uint16_t max_nframe;

} memalloc_context_t;

/* We only support being started once, so we use a global context for the whole
   module. If we ever want to be started multiple times, we'd need a more
   object-oriented approach and allocate a context per object.
*/
static memalloc_context_t global_memalloc_ctx;
#ifdef PY312_AND_LATER
static memalloc_context_t global_memalloc_ctx_mem;
#endif // PY312_AND_LATER

static bool memalloc_enabled = false;
static std::once_flag memalloc_fork_handler_once_flag;

/* Interpreter that called start().  NULL when not profiling.
 *
 * Used by memalloc_module_free to reject teardown requests from
 * subinterpreters: if a subinterpreter imports and then destroys _memalloc
 * while the main interpreter is profiling, m_free would otherwise see
 * memalloc_enabled==true and tear down the main interpreter's hooks.
 *
 * The hooks are process-wide, but all memalloc state relies on the owning
 * interpreter's GIL.  From Python 3.12, a subinterpreter can have its own GIL
 * and allocate in parallel, so the hooks only track allocations made in this
 * interpreter (see memalloc_on_owning_interp).  It is atomic because those
 * other interpreters read it without holding the owning GIL. */
static std::atomic<PyInterpreterState*> g_owning_interp{ nullptr };

/* Whether the calling thread runs in the interpreter that started memalloc,
 * so the hooks may touch memalloc state.
 *
 * Objects are never shared between interpreters with their own GIL, and each
 * of them has its own object allocator state, so a block tracked by the owning
 * interpreter is not reallocated or freed by another one.  Were that to
 * happen, skipping the untrack would only leave a stale live heap sample,
 * whereas untracking would race with the owning interpreter.
 *
 * The owning interpreter sees its own store under its GIL.  Other interpreters
 * may see any value, none of which is their own interpreter, so a relaxed load
 * is enough.  A thread without a thread state is never the owning one.
 *
 * The owner is loaded before the thread state: it is NULL while memalloc is
 * stopped, so hooks left installed under another allocator then pay only that
 * load.
 *
 * Before 3.12 every interpreter shares the one GIL, so tracking all of them is
 * safe and stays unchanged. */
static inline bool
memalloc_on_owning_interp()
{
#ifdef PY312_AND_LATER
    const PyInterpreterState* const owner = g_owning_interp.load(std::memory_order_relaxed);
    if (owner == nullptr)
        return false;
#ifdef PY313_AND_LATER
    const PyThreadState* const tstate = PyThreadState_GetUnchecked();
#else
    const PyThreadState* const tstate = _PyThreadState_UncheckedGet();
#endif // PY313_AND_LATER
    return tstate != nullptr && tstate->interp == owner;
#else
    return true;
#endif // PY312_AND_LATER
}

/* Two-slot buffer for atomically publishing the saved (original) allocator.
 *
 * Each start() cycle writes into the slot at index g_saved_alloc_slot (then
 * flips the index) and then atomically publishes the pointer via
 * g_saved_alloc_pub.  Hooks load the pointer atomically, so a hook from
 * cycle N always refers to g_saved_alloc_buf[N%2] while start() for cycle
 * N+1 writes to g_saved_alloc_buf[(N+1)%2].  These are disjoint memory
 * locations, so no data race exists on the struct fields themselves.
 *
 * g_saved_alloc_pub is published before the hooks are first installed and is
 * never cleared, so a hook that runs after stop() always forwards to a valid
 * allocator.  That happens when a third party saved our hooks while they were
 * installed and reinstalls them later, as tracemalloc.stop() does. */
static PyMemAllocatorEx g_saved_alloc_buf[2];
static int g_saved_alloc_slot = 0;
static std::atomic<const PyMemAllocatorEx*> g_saved_alloc_pub{ nullptr };

/* Whether the OBJ hooks are installed.  stop() only uninstalls them while they
 * are the current allocator, and start() doesn't reinstall hooks left installed
 * (see "Allocator hooks are uninstalled only while they are on top" in
 * docs/Architecture.md).  CPython never unloads extension modules, so hooks left
 * installed stay valid after the module object is freed. */
static bool g_obj_hooks_installed = false;
/* The OBJ hooks start() installs, so stop() can tell whether they are current. */
static PyMemAllocatorEx g_alloc_obj;

#ifdef PY312_AND_LATER
/* MEM-domain saved allocator — same two-slot scheme as OBJ above, kept as
 * an independent buffer + atomic pair so each domain's lifecycle is fully
 * isolated from OBJ. */
static PyMemAllocatorEx g_saved_alloc_mem_buf[2];
static int g_saved_alloc_mem_slot = 0;
static std::atomic<const PyMemAllocatorEx*> g_saved_alloc_mem_pub{ nullptr };
/* Whether the MEM hooks are installed, like g_obj_hooks_installed. */
static bool g_mem_hooks_installed = false;
static PyMemAllocatorEx g_alloc_mem;
/* Whether the MEM hooks track allocations.  A start() without the MEM domain
 * can leave the MEM hooks of an earlier start() installed.  It is atomic, like
 * g_owning_interp, because the hooks read it before checking the interpreter. */
static std::atomic<bool> g_mem_tracking{ false };
#endif // PY312_AND_LATER

/* Save current as the allocator the hooks forward to, unless current routes
 * into the hooks themselves.  That happens when a third party saved our hooks
 * while they were installed and reinstalled them after stop(); saving them
 * would make every hook call itself forever, so keep forwarding to the
 * allocator saved by an earlier start() instead.
 *
 * Called with the GIL held.  slot is the buffer index that is not published,
 * so writing it cannot race with a hook copying the published one. */
static void
memalloc_save_original_allocator(const PyMemAllocatorEx& current,
                                 const PyMemAllocatorEx& hooks,
                                 PyMemAllocatorEx (&buf)[2],
                                 int& slot,
                                 std::atomic<const PyMemAllocatorEx*>& pub)
{
    if (current.malloc == hooks.malloc || current.calloc == hooks.calloc || current.realloc == hooks.realloc ||
        current.free == hooks.free) {
        return;
    }
    buf[slot] = current;
    pub.store(&buf[slot], std::memory_order_release);
    slot = 1 - slot;
}

/* Return whether allocator calls any of hooks directly. */
static bool
memalloc_allocator_calls_hooks(const PyMemAllocatorEx& allocator, const PyMemAllocatorEx& hooks)
{
    return allocator.malloc == hooks.malloc || allocator.calloc == hooks.calloc || allocator.realloc == hooks.realloc ||
           allocator.free == hooks.free;
}

/* Return whether the current allocator of domain is exactly hooks, ctx included. */
static bool
memalloc_hooks_are_current(PyMemAllocatorDomain domain, const PyMemAllocatorEx& hooks)
{
    PyMemAllocatorEx current;
    PyMem_GetAllocator(domain, &current);
    return current.ctx == hooks.ctx && current.malloc == hooks.malloc && current.calloc == hooks.calloc &&
           current.realloc == hooks.realloc && current.free == hooks.free;
}

static void
memalloc_free(void* Py_UNUSED(ctx), void* ptr)
{
    if (ptr == NULL)
        return;

#ifdef MEMALLOC_ASSERT_ON_REENTRY
    /* Abort in test builds if we're re-entering from the malloc hook.
     * In production we can't abort or skip untrack (skipping would leak
     * heap tracker entries), so we just let it proceed — direct struct
     * access frame walking avoids calling CPython APIs that could free and is thus safe. */
    if (MEMALLOC_ON_THREAD) {
        _memalloc_abort_free_reentry();
    }
#endif // MEMALLOC_ASSERT_ON_REENTRY

    /* Load atomically so we see a consistent slot written by start() even if
     * a concurrent restart is in progress.  It is only NULL before the first
     * start(), when the hooks are not installed; the guard matches alloc and
     * realloc. */
    const PyMemAllocatorEx* const saved = g_saved_alloc_pub.load(std::memory_order_acquire);
    if (!saved)
        return;
    PyMemAllocatorEx alloc = *saved;
    if (!alloc.free)
        return;
    if (memalloc_on_owning_interp())
        memalloc_heap_untrack_no_cpython(ptr);
    alloc.free(alloc.ctx, ptr);
}

static void*
memalloc_alloc(int use_calloc, void* ctx, size_t nelem, size_t elsize)
{
    void* ptr;
    memalloc_context_t* memalloc_ctx = (memalloc_context_t*)ctx;

    /* Load the saved allocator atomically.  g_saved_alloc_pub points into a
     * two-slot buffer; start() always writes to the slot that no in-flight
     * hook from the previous cycle is reading, so the struct copy below is
     * data-race-free.  A NULL guard matches realloc and free. */
    const PyMemAllocatorEx* const saved = g_saved_alloc_pub.load(std::memory_order_acquire);
    if (!saved)
        return nullptr;
    PyMemAllocatorEx alloc = *saved;

    if (use_calloc) {
        if (!alloc.calloc)
            return nullptr;
        ptr = alloc.calloc(alloc.ctx, nelem, elsize);
    } else {
        if (!alloc.malloc)
            return nullptr;
        ptr = alloc.malloc(alloc.ctx, nelem * elsize);
    }

    if (ptr && memalloc_on_owning_interp()) {
        memalloc_heap_track_invokes_cpython(memalloc_ctx->max_nframe, ptr, nelem * elsize, memalloc_ctx->domain);
    }

    return ptr;
}

static void*
memalloc_malloc(void* ctx, size_t size)
{
    return memalloc_alloc(0, ctx, 1, size);
}

static void*
memalloc_calloc(void* ctx, size_t nelem, size_t elsize)
{
    return memalloc_alloc(1, ctx, nelem, elsize);
}

static void*
memalloc_realloc(void* ctx, void* ptr, size_t new_size)
{
    memalloc_context_t* memalloc_ctx = (memalloc_context_t*)ctx;
    /* Load atomically — same two-slot scheme as memalloc_alloc. */
    const PyMemAllocatorEx* const saved = g_saved_alloc_pub.load(std::memory_order_acquire);
    if (!saved)
        return nullptr;
    PyMemAllocatorEx alloc = *saved;
    if (!alloc.realloc)
        return nullptr;
    void* ptr2 = alloc.realloc(alloc.ctx, ptr, new_size);
    if (!memalloc_on_owning_interp())
        return ptr2;
    // The owning interpreter's GIL is held here since we're using PYMEM_DOMAIN_OBJ.
    // TODO(dsn): With Python free-threading, allocators must be thread-safe even for non-RAW domains.
    // We may need to add synchronization here in the future to avoid races between realloc and untrack.
    if (ptr2) {
        memalloc_heap_untrack_no_cpython(ptr);
        memalloc_heap_track_invokes_cpython(memalloc_ctx->max_nframe, ptr2, new_size, memalloc_ctx->domain);
    } else if (new_size == 0 && ptr != NULL) {
        // realloc(ptr, 0) is implementation-defined: some allocators (including
        // glibc) free ptr and return NULL.  In that case ptr is gone and must be
        // untracked so allocs_m doesn't keep a dangling/stale entry forever.
        // When new_size > 0 and ptr2 == NULL the allocation failed; ptr is
        // still valid and must stay tracked, so we only act on new_size == 0.
        memalloc_heap_untrack_no_cpython(ptr);
    }

    return ptr2;
}

#ifdef PY312_AND_LATER
/* ---------------------------------------------------------------------------
 * PYMEM_DOMAIN_MEM hooks — direct copies of the OBJ hooks above, reading
 * the MEM-domain saved-allocator atomic pair. Kept as separate function
 * definitions (rather than parameterizing hooks) so each function
 * can be reverted independently of the other.
 * --------------------------------------------------------------------------- */

static void
memalloc_free_mem(void* Py_UNUSED(ctx), void* ptr)
{
    if (ptr == NULL)
        return;

#ifdef MEMALLOC_ASSERT_ON_REENTRY
    if (MEMALLOC_ON_THREAD) {
        _memalloc_abort_free_reentry();
    }
#endif // MEMALLOC_ASSERT_ON_REENTRY

    const PyMemAllocatorEx* const saved = g_saved_alloc_mem_pub.load(std::memory_order_acquire);
    if (!saved)
        return;
    PyMemAllocatorEx alloc = *saved;
    if (!alloc.free)
        return;
    if (g_mem_tracking.load(std::memory_order_relaxed) && memalloc_on_owning_interp())
        memalloc_heap_untrack_no_cpython(ptr);
    alloc.free(alloc.ctx, ptr);
}

static void*
memalloc_alloc_mem(int use_calloc, void* ctx, size_t nelem, size_t elsize)
{
    void* ptr;
    memalloc_context_t* memalloc_ctx = (memalloc_context_t*)ctx;

    const PyMemAllocatorEx* const saved = g_saved_alloc_mem_pub.load(std::memory_order_acquire);
    if (!saved)
        return nullptr;
    PyMemAllocatorEx alloc = *saved;

    if (use_calloc) {
        if (!alloc.calloc)
            return nullptr;
        ptr = alloc.calloc(alloc.ctx, nelem, elsize);
    } else {
        if (!alloc.malloc)
            return nullptr;
        ptr = alloc.malloc(alloc.ctx, nelem * elsize);
    }

    if (ptr && g_mem_tracking.load(std::memory_order_relaxed) && memalloc_on_owning_interp()) {
        memalloc_heap_track_invokes_cpython(memalloc_ctx->max_nframe, ptr, nelem * elsize, memalloc_ctx->domain);
    }

    return ptr;
}

static void*
memalloc_malloc_mem(void* ctx, size_t size)
{
    return memalloc_alloc_mem(0, ctx, 1, size);
}

static void*
memalloc_calloc_mem(void* ctx, size_t nelem, size_t elsize)
{
    return memalloc_alloc_mem(1, ctx, nelem, elsize);
}

static void*
memalloc_realloc_mem(void* ctx, void* ptr, size_t new_size)
{
    memalloc_context_t* memalloc_ctx = (memalloc_context_t*)ctx;
    const PyMemAllocatorEx* const saved = g_saved_alloc_mem_pub.load(std::memory_order_acquire);
    if (!saved)
        return nullptr;
    PyMemAllocatorEx alloc = *saved;
    if (!alloc.realloc)
        return nullptr;
    void* ptr2 = alloc.realloc(alloc.ctx, ptr, new_size);
    if (!g_mem_tracking.load(std::memory_order_relaxed) || !memalloc_on_owning_interp()) {
        return ptr2;
    }
    if (ptr2) {
        memalloc_heap_untrack_no_cpython(ptr);
        memalloc_heap_track_invokes_cpython(memalloc_ctx->max_nframe, ptr2, new_size, memalloc_ctx->domain);
    } else if (new_size == 0 && ptr != NULL) {
        memalloc_heap_untrack_no_cpython(ptr);
    }

    return ptr2;
}
#endif // PY312_AND_LATER

PyDoc_STRVAR(memalloc_start_doc,
             "start($module, max_nframe, heap_sample_interval, mem_domain_enabled)\n"
             "--\n"
             "\n"
             "Start tracing Python memory allocations.\n"
             "\n"
             "Sets the maximum number of frames stored in the traceback of a\n"
             "trace to max_nframe.\n"
             "Sets the average number of bytes allocated between samples to\n"
             "heap_sample_interval.\n"
             "If heap_sample_interval is set to 0, it is disabled entirely.\n"
             "Enables profiling of PyMem_Malloc/Calloc/Realloc events (allocations in the Mem domain).\n"
             "Requires Python 3.12 or later.\n"
             "Returns True if memalloc's hooks are the current allocator afterwards.\n"
             "Returns False if they were left installed under another allocator, or another\n"
             "allocator replaced some of them: they aren't installed again, so the memory\n"
             "profile may be incomplete.\n");
static PyObject*
memalloc_start(PyObject* Py_UNUSED(module), PyObject* args)
{
    if (memalloc_enabled) {
        PyErr_SetString(PyExc_RuntimeError, "the memalloc module is already started");
        return nullptr;
    }

    // Ensure profile_state is initialized before creating Sample objects
    // This initializes the Sample::profile_state which is required for Sample objects to work correctly
    // ddup_start() uses std::call_once, so it's safe to call multiple times
    // ddup_start also registers fork handlers for various components, so if
    // any of memalloc's states refer to states that are reset after fork,
    // memalloc also has to clear its state after fork via below fork handler.
    ddup_start();

    // Register fork handler
    // Mainly to clear the heap tracker state before running any Python code,
    // otherwise it can lead to undefined behaviors and/or crashes, ref:
    // incident-48649.
    // We use std::call_once as registered fork handlers persist after fork, and
    // we want to ensure that the fork handlers are registered only once per
    // process, even when the memory profiler is restarted after fork.
    std::call_once(memalloc_fork_handler_once_flag,
                   []() { pthread_atfork(nullptr, nullptr, memalloc_heap_postfork_child); });

    char* val = getenv("_DD_MEMALLOC_DEBUG_RNG_SEED");
    if (val) {
        /* NB: we don't bother checking whether val is actually a valid integer.
         * Doesn't really matter as long as it's consistent */
        srand(atoi(val));
    }

    long max_nframe;
    long long int heap_sample_size;
    int enable_mem_domain;

    /* Store short ints in ints so we're sure they fit */
    if (!PyArg_ParseTuple(args, "lLp", &max_nframe, &heap_sample_size, &enable_mem_domain)) {
        // Don't set an error string, ParseTuple will set it to a TypeError already.
        return nullptr;
    }

    if (max_nframe < 1 || max_nframe > TRACEBACK_MAX_NFRAME) {
        PyErr_Format(PyExc_ValueError, "the number of frames must be in range [1; %u]", TRACEBACK_MAX_NFRAME);
        return nullptr;
    }

    global_memalloc_ctx.max_nframe = (uint16_t)max_nframe;

    if (heap_sample_size < 0 || heap_sample_size > MAX_HEAP_SAMPLE_SIZE) {
        PyErr_Format(PyExc_ValueError, "the heap sample size must be in range [0; %u]", MAX_HEAP_SAMPLE_SIZE);
        return nullptr;
    }

    if (!memalloc_heap_tracker_init_no_cpython((uint32_t)heap_sample_size)) {
        PyErr_SetString(PyExc_RuntimeError, "failed to initialize heap tracker");
        return nullptr;
    }

    PyMemAllocatorEx& alloc = g_alloc_obj;

    alloc.malloc = memalloc_malloc;
    alloc.calloc = memalloc_calloc;
    alloc.realloc = memalloc_realloc;
    alloc.free = memalloc_free;

    alloc.ctx = &global_memalloc_ctx;

    global_memalloc_ctx.domain = PYMEM_DOMAIN_OBJ;

    /* Set before the hooks are installed, so they track this interpreter's
     * allocations from the first one. */
    g_owning_interp.store(PyInterpreterState_Get(), std::memory_order_relaxed);

    /* Write the saved (original) allocator into whichever slot is NOT
     * currently being read by hooks from the previous cycle, then publish the
     * pointer atomically.  Because start() and the previous stop() hold the
     * GIL sequentially, all in-flight hooks from the prior cycle are already
     * using the *old* slot; writing to the new slot is therefore data-race-free. */
    PyMemAllocatorEx current;
    PyMem_GetAllocator(PYMEM_DOMAIN_OBJ, &current);
    bool hooks_on_top = true;
    if (memalloc_allocator_calls_hooks(current, alloc)) {
        g_obj_hooks_installed = true;
        /* Another allocator may have replaced some of the hooks. */
        hooks_on_top = memalloc_hooks_are_current(PYMEM_DOMAIN_OBJ, alloc);
    } else if (g_obj_hooks_installed) {
        hooks_on_top = false;
    } else {
        memalloc_save_original_allocator(current, alloc, g_saved_alloc_buf, g_saved_alloc_slot, g_saved_alloc_pub);
        PyMem_SetAllocator(PYMEM_DOMAIN_OBJ, &alloc);
        g_obj_hooks_installed = true;
    }

#ifdef PY312_AND_LATER
    if (enable_mem_domain) {
        PyMemAllocatorEx& alloc_mem = g_alloc_mem;
        alloc_mem.malloc = memalloc_malloc_mem;
        alloc_mem.calloc = memalloc_calloc_mem;
        alloc_mem.realloc = memalloc_realloc_mem;
        alloc_mem.free = memalloc_free_mem;
        alloc_mem.ctx = &global_memalloc_ctx_mem;

        global_memalloc_ctx_mem.max_nframe = (uint16_t)max_nframe;
        global_memalloc_ctx_mem.domain = PYMEM_DOMAIN_MEM;

        PyMemAllocatorEx current_mem;
        PyMem_GetAllocator(PYMEM_DOMAIN_MEM, &current_mem);
        if (memalloc_allocator_calls_hooks(current_mem, alloc_mem)) {
            g_mem_hooks_installed = true;
            hooks_on_top = hooks_on_top && memalloc_hooks_are_current(PYMEM_DOMAIN_MEM, alloc_mem);
        } else if (g_mem_hooks_installed) {
            hooks_on_top = false;
        } else {
            memalloc_save_original_allocator(
              current_mem, alloc_mem, g_saved_alloc_mem_buf, g_saved_alloc_mem_slot, g_saved_alloc_mem_pub);
            PyMem_SetAllocator(PYMEM_DOMAIN_MEM, &alloc_mem);
            g_mem_hooks_installed = true;
        }
    }
    g_mem_tracking.store(enable_mem_domain != 0, std::memory_order_relaxed);
#else
    (void)enable_mem_domain; // silence -Wunused-variable on Python < 3.12
#endif // PY312_AND_LATER

    memalloc_enabled = true;

    return PyBool_FromLong(hooks_on_top);
}

PyDoc_STRVAR(memalloc_stop_doc,
             "stop($module, /)\n"
             "--\n"
             "\n"
             "Stop tracing Python memory allocations.\n"
             "\n"
             "Also clear traces of memory blocks allocated by Python.");
static PyObject*
memalloc_stop(PyObject* Py_UNUSED(module), PyObject* Py_UNUSED(args))
{
    if (!memalloc_enabled) {
        PyErr_SetString(PyExc_RuntimeError, "the memalloc module was not started");
        return NULL;
    }

    /* First, uninstall our wrappers where they are the current allocator (see
     * g_obj_hooks_installed). There may still be calls to our wrapper in progress,
     * if they happened to release the GIL.
     * NB: We're assuming here that this is not called concurrently with iter_events
     * or memalloc_heap. The higher-level collector deals with this.
     *
     * Load atomically so we see the fully-written slot published by start().
     * The saved allocators stay published: hooks still running, or reinstalled
     * later by a third party, keep forwarding to them.  With the heap tracker
     * gone they record nothing. */
    const PyMemAllocatorEx* saved = g_saved_alloc_pub.load(std::memory_order_acquire);
    if (saved && memalloc_hooks_are_current(PYMEM_DOMAIN_OBJ, g_alloc_obj)) {
        PyMemAllocatorEx restore = *saved;
        PyMem_SetAllocator(PYMEM_DOMAIN_OBJ, &restore);
        g_obj_hooks_installed = false;
    }

#ifdef PY312_AND_LATER
    const PyMemAllocatorEx* saved_mem = g_saved_alloc_mem_pub.load(std::memory_order_acquire);
    if (g_mem_hooks_installed && saved_mem && memalloc_hooks_are_current(PYMEM_DOMAIN_MEM, g_alloc_mem)) {
        PyMemAllocatorEx restore_mem = *saved_mem;
        PyMem_SetAllocator(PYMEM_DOMAIN_MEM, &restore_mem);
        g_mem_hooks_installed = false;
    }
    g_mem_tracking.store(false, std::memory_order_relaxed);
#endif // PY312_AND_LATER

    memalloc_heap_tracker_deinit_no_cpython();

    memalloc_enabled = false;
    g_owning_interp.store(nullptr, std::memory_order_relaxed);

    Py_RETURN_NONE;
}

PyDoc_STRVAR(memalloc_heap_py_doc,
             "heap($module, /)\n"
             "--\n"
             "\n"
             "Export sampled heap allocations to the pprof profile.\n");
static PyObject*
memalloc_heap_py(PyObject* Py_UNUSED(module), PyObject* Py_UNUSED(args))
{
    if (!memalloc_enabled) {
        PyErr_SetString(PyExc_RuntimeError, "the memalloc module was not started");
        return NULL;
    }

    memalloc_heap_no_cpython();
    Py_RETURN_NONE;
}

PyDoc_STRVAR(memalloc_is_started_doc,
             "is_started($module, /)\n"
             "--\n"
             "\n"
             "Return True if memory allocation tracing is started.\n");
static PyObject*
memalloc_is_started(PyObject* Py_UNUSED(module), PyObject* Py_UNUSED(args))
{
    return PyBool_FromLong(memalloc_enabled);
}

PyDoc_STRVAR(module_doc, "Module to trace memory blocks allocated by Python.");

/* Called by CPython when the module object is deallocated
 *
 * PyMem_SetAllocator only copies a struct; it is safe to call here even during
 * late-stage shutdown. The heap-tracker deinit frees C++ objects only (no
 * CPython API calls), so it is also safe.
 *
 * All profiling state is process-global (m_size=0), so we record g_owning_interp
 * at start() and bail here if the current interpreter is not the one that started
 * profiling.
 */
static void
memalloc_module_free(void* Py_UNUSED(module))
{
    if (!memalloc_enabled)
        return;

    /* Ignore teardown triggered by a subinterpreter that is not the one that
     * called start(). */
    if (PyInterpreterState_Get() != g_owning_interp.load(std::memory_order_relaxed))
        return;

    /* As in stop(), the saved allocators stay published for any hook that
     * still runs. */
    const PyMemAllocatorEx* saved = g_saved_alloc_pub.load(std::memory_order_acquire);
    if (saved && memalloc_hooks_are_current(PYMEM_DOMAIN_OBJ, g_alloc_obj)) {
        PyMemAllocatorEx restore = *saved;
        PyMem_SetAllocator(PYMEM_DOMAIN_OBJ, &restore);
        g_obj_hooks_installed = false;
    }

#ifdef PY312_AND_LATER
    const PyMemAllocatorEx* saved_mem = g_saved_alloc_mem_pub.load(std::memory_order_acquire);
    if (g_mem_hooks_installed && saved_mem && memalloc_hooks_are_current(PYMEM_DOMAIN_MEM, g_alloc_mem)) {
        PyMemAllocatorEx restore_mem = *saved_mem;
        PyMem_SetAllocator(PYMEM_DOMAIN_MEM, &restore_mem);
        g_mem_hooks_installed = false;
    }
    g_mem_tracking.store(false, std::memory_order_relaxed);
#endif // PY312_AND_LATER

    memalloc_heap_tracker_deinit_no_cpython();
    memalloc_enabled = false;
    g_owning_interp.store(nullptr, std::memory_order_relaxed);
}

/* Directly invoke the module-free cleanup path without waiting for the module
 * object to be deallocated. */
static PyObject*
memalloc_test_invoke_module_free(PyObject* Py_UNUSED(module), PyObject* Py_UNUSED(args))
{
    memalloc_module_free(nullptr);
    Py_RETURN_NONE;
}

/* Return True iff module_def.m_free points to memalloc_module_free.
 * module_def is defined after the method table, so we snapshot .m_free at
 * PyInit time into g_module_def_m_free and read it here. */
static freefunc g_module_def_m_free = nullptr;
static PyObject*
memalloc_test_m_free_registered(PyObject* Py_UNUSED(module), PyObject* Py_UNUSED(args))
{
    return PyBool_FromLong(g_module_def_m_free == memalloc_module_free);
}

/* Reseed the running heap tracker's PRNG with the given seed and return the next sampling target it
 * draws, so tests can check the draw for a heap sample size deterministically. */
static PyObject*
memalloc_test_heap_next_sample_size(PyObject* Py_UNUSED(module), PyObject* seed_obj)
{
    const unsigned long long seed = PyLong_AsUnsignedLongLong(seed_obj);
    if (seed == static_cast<unsigned long long>(-1) && PyErr_Occurred()) {
        return nullptr;
    }
    uint64_t sample_size = 0;
    if (!memalloc_heap_test_next_sample_size_no_cpython(seed, &sample_size)) {
        PyErr_SetString(PyExc_RuntimeError, "the memalloc module was not started");
        return nullptr;
    }
    return PyLong_FromUnsignedLongLong(sample_size);
}

/* Reseed the running heap tracker's PRNG with the given seed and return the total heap-live-samples
 * count of n sampled allocations of the given size, so tests can check the weights deterministically. */
static PyObject*
memalloc_test_heap_live_count_sum(PyObject* Py_UNUSED(module), PyObject* args)
{
    Py_ssize_t size = 0;
    unsigned long long seed = 0;
    Py_ssize_t n = 0;
    if (!PyArg_ParseTuple(args, "nKn", &size, &seed, &n)) {
        return nullptr;
    }
    if (size < 0 || n < 0) {
        PyErr_SetString(PyExc_ValueError, "size and n must be non-negative");
        return nullptr;
    }
    uint64_t sum = 0;
    if (!memalloc_heap_test_live_count_sum_no_cpython(
          static_cast<size_t>(size), seed, static_cast<uint64_t>(n), &sum)) {
        PyErr_SetString(PyExc_RuntimeError, "the memalloc module was not started");
        return nullptr;
    }
    return PyLong_FromUnsignedLongLong(sum);
}

static PyMethodDef module_methods_all[] = {
    { "start", (PyCFunction)memalloc_start, METH_VARARGS, memalloc_start_doc },
    { "stop", (PyCFunction)memalloc_stop, METH_NOARGS, memalloc_stop_doc },
    { "heap", (PyCFunction)memalloc_heap_py, METH_NOARGS, memalloc_heap_py_doc },
    { "is_started", (PyCFunction)memalloc_is_started, METH_NOARGS, memalloc_is_started_doc },
    { "_test_invoke_module_free",
      (PyCFunction)memalloc_test_invoke_module_free,
      METH_NOARGS,
      "Test helper: invoke module-free cleanup directly." },
    { "_test_m_free_registered",
      (PyCFunction)memalloc_test_m_free_registered,
      METH_NOARGS,
      "Test helper: True iff module_def.m_free == memalloc_module_free." },
    { "_test_heap_next_sample_size",
      (PyCFunction)memalloc_test_heap_next_sample_size,
      METH_O,
      "Test helper: reseed the heap tracker's PRNG and return its next sampling target." },
    { "_test_heap_live_count_sum",
      (PyCFunction)memalloc_test_heap_live_count_sum,
      METH_VARARGS,
      "Test helper: reseed the heap tracker's PRNG and return the summed heap-live-samples of n samples." },
    /* sentinel */
    { NULL, NULL, 0, NULL }
};

static struct PyModuleDef module_def = {
    PyModuleDef_HEAD_INIT, "_memalloc", module_doc, 0, /* non-negative size to be able to unload the module */
    module_methods_all,    NULL,        NULL,       NULL, memalloc_module_free,
};

PyMODINIT_FUNC
PyInit__memalloc(void) // NOLINT(bugprone-reserved-identifier)
{
    PyObject* m;
    m = PyModule_Create(&module_def);
    if (m == NULL)
        return NULL;

    /* Snapshot module_def.m_free so _test_m_free_registered() can verify the
     * registration without needing a forward declaration of module_def. */
    g_module_def_m_free = module_def.m_free;

    return m;
}
