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

/* Whether start() ran without a matching stop().  The OBJ hooks can stay
 * installed after stop() and only track allocations while this is set. */
static bool memalloc_enabled = false;
static std::once_flag memalloc_fork_handler_once_flag;

/* Interpreter that called start().  Used by memalloc_module_free to reject
 * teardown requests from subinterpreters: if a subinterpreter imports and then
 * destroys _memalloc while the main interpreter is profiling, m_free would
 * otherwise see memalloc_enabled==true and tear down the main interpreter's
 * hooks.  NULL when not profiling. */
static PyInterpreterState* g_owning_interp = nullptr;

/* PEP 445 allocator hooks form a chain: each wrapper forwards to the allocator
 * that was current when it was installed.  Restoring an allocator out of order
 * drops the wrappers installed after it (stop() used to knock out a
 * tracemalloc started after memalloc), and saving an allocator that already
 * forwards into our hooks makes them call themselves.  So stop() restores the
 * saved allocator only while the hooks are the current allocator, so that
 * stopped profiling costs nothing and nothing set up later saves them, as
 * PyMem_SetupDebugHooks() does.  Otherwise it leaves them installed, with
 * tracking disabled, forwarding to the saved allocator.  A later start()
 * doesn't install them again while they are left installed: the allocator on
 * top of them may still call them, so saving it could make them call
 * themselves.  If a third party removed them from the chain, for example
 * tracemalloc.stop() restoring the allocator it saved before memalloc started,
 * the memory profile misses allocations until the process restarts.
 *
 * Only the OBJ and MEM domains are hooked, and CPython calls their allocators
 * with the GIL held, as it does start() and stop(); the heap tracker relies on
 * the GIL.  The saved allocator is published through a two-slot buffer all
 * the same: on 3.12+ an interpreter with its own GIL runs the hooks in
 * parallel, so a hook can run under that GIL while start() saves a new
 * allocator.  start() writes the slot that is not published and then
 * publishes it with release ordering, and each hook call loads the published
 * pointer once with acquire ordering and copies the slot it points to.  A hook
 * from cycle N reads one slot while start() for cycle N+1 writes the other
 * one; these are disjoint memory locations, so no data race exists on the
 * struct fields themselves.  saved is published before the hooks are first
 * installed and is never cleared, so a hook that runs after stop() always
 * forwards to a valid allocator. */
typedef struct memalloc_domain_hooks_t
{
    /* The two slots saved points into. */
    PyMemAllocatorEx saved_slots[2];
    /* The allocator the hooks forward to. */
    std::atomic<const PyMemAllocatorEx*> saved{ nullptr };
    /* Whether the hooks are installed, so saved is set.  The hooks keep
     * forwarding to saved after they are uninstalled, for a third party that
     * still calls them. */
    bool installed;
} memalloc_domain_hooks_t;

static memalloc_domain_hooks_t g_obj_hooks;
/* The hooks start() installs, kept so stop() can tell whether they are still
 * the current allocator. */
static PyMemAllocatorEx g_alloc_obj;

#ifdef PY312_AND_LATER
static memalloc_domain_hooks_t g_mem_hooks;
static PyMemAllocatorEx g_alloc_mem;
/* Whether the MEM hooks track allocations.  A start() without the MEM domain
 * can leave the MEM hooks of an earlier start() installed, so memalloc_enabled
 * is not enough. */
static bool g_mem_tracking = false;
#endif // PY312_AND_LATER

/* Return whether allocator calls any of the hooks in alloc directly. */
static bool
memalloc_allocator_has_hooks(const PyMemAllocatorEx& allocator, const PyMemAllocatorEx& alloc)
{
    return allocator.malloc == alloc.malloc || allocator.calloc == alloc.calloc || allocator.realloc == alloc.realloc ||
           allocator.free == alloc.free;
}

/* Return whether allocator is exactly the hooks in alloc, ctx included. */
static bool
memalloc_allocator_is_hooks(const PyMemAllocatorEx& allocator, const PyMemAllocatorEx& alloc)
{
    return allocator.ctx == alloc.ctx && allocator.malloc == alloc.malloc && allocator.calloc == alloc.calloc &&
           allocator.realloc == alloc.realloc && allocator.free == alloc.free;
}

/* Make the allocator of domain go through alloc, our hooks, and return false
 * if it may not: the hooks were left installed and the allocator installed on
 * top of them doesn't call them directly, and start() doesn't install them
 * over it (see memalloc_domain_hooks_t).  Install them, saving the current
 * allocator, only if they are not installed and the current allocator doesn't
 * call them, so it can't call back into them.  The current allocator can call
 * them after stop() uninstalled them, if a third party that saved an allocator
 * calling them restored it; saved still holds the allocator they forward to. */
static bool
memalloc_install_hooks(PyMemAllocatorDomain domain, memalloc_domain_hooks_t& hooks, PyMemAllocatorEx& alloc)
{
    PyMemAllocatorEx current;
    PyMem_GetAllocator(domain, &current);
    if (memalloc_allocator_has_hooks(current, alloc)) {
        hooks.installed = true;
        return true;
    }
    if (hooks.installed)
        return false;
    const PyMemAllocatorEx* const published = hooks.saved.load(std::memory_order_acquire);
    PyMemAllocatorEx& unpublished = hooks.saved_slots[published == &hooks.saved_slots[0] ? 1 : 0];
    unpublished = current;
    hooks.saved.store(&unpublished, std::memory_order_release);
    hooks.installed = true;
    PyMem_SetAllocator(domain, &alloc);
    return true;
}

/* Restore the allocator the hooks of domain forward to if the hooks, alloc,
 * are the current allocator.  Otherwise something was installed on top of
 * them, which restoring would drop, so leave them installed. */
static void
memalloc_uninstall_hooks_if_top(PyMemAllocatorDomain domain,
                                memalloc_domain_hooks_t& hooks,
                                const PyMemAllocatorEx& alloc)
{
    if (!hooks.installed)
        return;
    PyMemAllocatorEx current;
    PyMem_GetAllocator(domain, &current);
    if (!memalloc_allocator_is_hooks(current, alloc))
        return;
    PyMemAllocatorEx restore = *hooks.saved.load(std::memory_order_acquire);
    PyMem_SetAllocator(domain, &restore);
    hooks.installed = false;
}

/* Uninstall the hooks of the domains where they are the current allocator. */
static void
memalloc_uninstall_hooks_on_top(void)
{
#ifdef PY312_AND_LATER
    memalloc_uninstall_hooks_if_top(PYMEM_DOMAIN_MEM, g_mem_hooks, g_alloc_mem);
#endif // PY312_AND_LATER
    memalloc_uninstall_hooks_if_top(PYMEM_DOMAIN_OBJ, g_obj_hooks, g_alloc_obj);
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

    if (memalloc_enabled)
        memalloc_heap_untrack_no_cpython(ptr);
    const PyMemAllocatorEx alloc = *g_obj_hooks.saved.load(std::memory_order_acquire);
    alloc.free(alloc.ctx, ptr);
}

static void*
memalloc_alloc(int use_calloc, void* ctx, size_t nelem, size_t elsize)
{
    void* ptr;
    memalloc_context_t* memalloc_ctx = (memalloc_context_t*)ctx;

    const PyMemAllocatorEx alloc = *g_obj_hooks.saved.load(std::memory_order_acquire);
    if (use_calloc) {
        ptr = alloc.calloc(alloc.ctx, nelem, elsize);
    } else {
        ptr = alloc.malloc(alloc.ctx, nelem * elsize);
    }

    if (ptr && memalloc_enabled) {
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
    const PyMemAllocatorEx alloc = *g_obj_hooks.saved.load(std::memory_order_acquire);
    void* ptr2 = alloc.realloc(alloc.ctx, ptr, new_size);
    if (!memalloc_enabled) {
        return ptr2;
    }
    // The GIL is held here since we're using PYMEM_DOMAIN_OBJ.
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
 * the MEM-domain saved allocator and checking g_mem_tracking. Kept as separate
 * function definitions (rather than parameterizing hooks) so each function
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

    /* Each start() creates a new heap tracker, so it only holds MEM
     * allocations while g_mem_tracking is set. */
    if (g_mem_tracking)
        memalloc_heap_untrack_no_cpython(ptr);
    const PyMemAllocatorEx alloc = *g_mem_hooks.saved.load(std::memory_order_acquire);
    alloc.free(alloc.ctx, ptr);
}

static void*
memalloc_alloc_mem(int use_calloc, void* ctx, size_t nelem, size_t elsize)
{
    void* ptr;
    memalloc_context_t* memalloc_ctx = (memalloc_context_t*)ctx;

    const PyMemAllocatorEx alloc = *g_mem_hooks.saved.load(std::memory_order_acquire);
    if (use_calloc) {
        ptr = alloc.calloc(alloc.ctx, nelem, elsize);
    } else {
        ptr = alloc.malloc(alloc.ctx, nelem * elsize);
    }

    if (ptr && g_mem_tracking) {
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
    const PyMemAllocatorEx alloc = *g_mem_hooks.saved.load(std::memory_order_acquire);
    void* ptr2 = alloc.realloc(alloc.ctx, ptr, new_size);
    if (!g_mem_tracking) {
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
             "Returns False if another allocator was installed on top of the hooks memalloc\n"
             "left installed, which it doesn't install again, so the memory profile may be\n"
             "incomplete, and True otherwise.\n");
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

    g_alloc_obj.malloc = memalloc_malloc;
    g_alloc_obj.calloc = memalloc_calloc;
    g_alloc_obj.realloc = memalloc_realloc;
    g_alloc_obj.free = memalloc_free;

    g_alloc_obj.ctx = &global_memalloc_ctx;

    global_memalloc_ctx.domain = PYMEM_DOMAIN_OBJ;

    bool hooks_on_top = memalloc_install_hooks(PYMEM_DOMAIN_OBJ, g_obj_hooks, g_alloc_obj);

#ifdef PY312_AND_LATER
    if (enable_mem_domain) {
        g_alloc_mem.malloc = memalloc_malloc_mem;
        g_alloc_mem.calloc = memalloc_calloc_mem;
        g_alloc_mem.realloc = memalloc_realloc_mem;
        g_alloc_mem.free = memalloc_free_mem;
        g_alloc_mem.ctx = &global_memalloc_ctx_mem;

        global_memalloc_ctx_mem.max_nframe = (uint16_t)max_nframe;
        global_memalloc_ctx_mem.domain = PYMEM_DOMAIN_MEM;

        hooks_on_top = memalloc_install_hooks(PYMEM_DOMAIN_MEM, g_mem_hooks, g_alloc_mem) && hooks_on_top;
    }
    g_mem_tracking = enable_mem_domain != 0;
#else
    (void)enable_mem_domain; // silence -Wunused-variable on Python < 3.12
#endif // PY312_AND_LATER

    memalloc_enabled = true;
    g_owning_interp = PyInterpreterState_Get();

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

    /* Uninstall the hooks where they are on top (see memalloc_domain_hooks_t);
     * the others keep forwarding to the saved allocators and, with tracking
     * disabled, record nothing.
     * NB: We're assuming here that this is not called concurrently with iter_events
     * or memalloc_heap. The higher-level collector deals with this. */
#ifdef PY312_AND_LATER
    g_mem_tracking = false;
#endif // PY312_AND_LATER
    memalloc_uninstall_hooks_on_top();
    memalloc_heap_tracker_deinit_no_cpython();

    memalloc_enabled = false;
    g_owning_interp = nullptr;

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
 * Disables tracking and uninstalls the hooks where they are on top like stop(),
 * leaving the others installed: CPython never unloads extension modules, so the
 * hook code and the saved allocators stay valid after the module object is
 * gone, and uninstalling them could knock out wrappers installed on top of
 * them. The heap-tracker deinit frees C++ objects only (no CPython API calls),
 * so it is safe even during late-stage shutdown.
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
    if (PyInterpreterState_Get() != g_owning_interp)
        return;

#ifdef PY312_AND_LATER
    g_mem_tracking = false;
#endif // PY312_AND_LATER
    memalloc_uninstall_hooks_on_top();
    memalloc_heap_tracker_deinit_no_cpython();
    memalloc_enabled = false;
    g_owning_interp = nullptr;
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
