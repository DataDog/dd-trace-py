// This file is part of "echion" which is released under MIT.
//
// Copyright (c) 2023 Gabriele N. Tornetta <phoenix1987@gmail.com>.

#pragma once

#define PY_SSIZE_T_CLEAN
#define Py_BUILD_CORE
#include <Python.h>

#if PY_VERSION_HEX >= 0x030b0000
#include <cpython/genobject.h>

#if PY_VERSION_HEX >= 0x030e0000
#include <cstddef>
#include <internal/pycore_frame.h>
#include <internal/pycore_interpframe.h>
#include <internal/pycore_interpframe_structs.h>
#include <internal/pycore_llist.h>
#include <internal/pycore_stackref.h>
#include <opcode.h>
#elif PY_VERSION_HEX >= 0x030d0000
#include <opcode.h>
#else
#include <cstddef>
#include <internal/pycore_frame.h>
#include <internal/pycore_opcode.h>
#endif // PY_VERSION_HEX >= 0x030d0000
#else
#include <genobject.h>
#include <opcode.h>
#endif

#include <cstdint>

#include <echion/strings.h>
#include <echion/vm.h>

constexpr ssize_t MAX_STACK_SIZE = 1 << 20; // 1 MiB

extern "C"
{

    typedef enum
    {
        STATE_PENDING,
        STATE_CANCELLED,
        STATE_FINISHED
    } fut_state;

#if PY_VERSION_HEX >= 0x030e0000
// Python 3.14+: New fields added (awaited_by, is_task, awaited_by_is_set)
#define FutureObj_HEAD(prefix)                                                                                         \
    PyObject_HEAD PyObject* prefix##_loop;                                                                             \
    PyObject* prefix##_callback0;                                                                                      \
    PyObject* prefix##_context0;                                                                                       \
    PyObject* prefix##_callbacks;                                                                                      \
    PyObject* prefix##_exception;                                                                                      \
    PyObject* prefix##_exception_tb;                                                                                   \
    PyObject* prefix##_result;                                                                                         \
    PyObject* prefix##_source_tb;                                                                                      \
    PyObject* prefix##_cancel_msg;                                                                                     \
    PyObject* prefix##_cancelled_exc;                                                                                  \
    PyObject* prefix##_awaited_by;                                                                                     \
    fut_state prefix##_state;                                                                                          \
    /* Used by profilers to make traversing the stack from an external                                                 \
       process faster. */                                                                                              \
    char prefix##_is_task;                                                                                             \
    char prefix##_awaited_by_is_set;                                                                                   \
    /* These bitfields need to be at the end of the struct                                                             \
       so that these and bitfields from TaskObj are contiguous.                                                        \
    */                                                                                                                 \
    unsigned prefix##_log_tb : 1;                                                                                      \
    unsigned prefix##_blocking : 1;

#elif PY_VERSION_HEX >= 0x030d0000
#define FutureObj_HEAD(prefix)                                                                                         \
    PyObject_HEAD PyObject* prefix##_loop;                                                                             \
    PyObject* prefix##_callback0;                                                                                      \
    PyObject* prefix##_context0;                                                                                       \
    PyObject* prefix##_callbacks;                                                                                      \
    PyObject* prefix##_exception;                                                                                      \
    PyObject* prefix##_exception_tb;                                                                                   \
    PyObject* prefix##_result;                                                                                         \
    PyObject* prefix##_source_tb;                                                                                      \
    PyObject* prefix##_cancel_msg;                                                                                     \
    PyObject* prefix##_cancelled_exc;                                                                                  \
    fut_state prefix##_state;                                                                                          \
    /* These bitfields need to be at the end of the struct                                                             \
       so that these and bitfields from TaskObj are contiguous.                                                        \
    */                                                                                                                 \
    unsigned prefix##_log_tb : 1;                                                                                      \
    unsigned prefix##_blocking : 1;

#elif PY_VERSION_HEX >= 0x030b0000
#define FutureObj_HEAD(prefix)                                                                                         \
    PyObject_HEAD PyObject* prefix##_loop;                                                                             \
    PyObject* prefix##_callback0;                                                                                      \
    PyObject* prefix##_context0;                                                                                       \
    PyObject* prefix##_callbacks;                                                                                      \
    PyObject* prefix##_exception;                                                                                      \
    PyObject* prefix##_exception_tb;                                                                                   \
    PyObject* prefix##_result;                                                                                         \
    PyObject* prefix##_source_tb;                                                                                      \
    PyObject* prefix##_cancel_msg;                                                                                     \
    fut_state prefix##_state;                                                                                          \
    int prefix##_log_tb;                                                                                               \
    int prefix##_blocking;                                                                                             \
    PyObject* dict;                                                                                                    \
    PyObject* prefix##_weakreflist;                                                                                    \
    PyObject* prefix##_cancelled_exc;

#elif PY_VERSION_HEX >= 0x030a0000
#define FutureObj_HEAD(prefix)                                                                                         \
    PyObject_HEAD PyObject* prefix##_loop;                                                                             \
    PyObject* prefix##_callback0;                                                                                      \
    PyObject* prefix##_context0;                                                                                       \
    PyObject* prefix##_callbacks;                                                                                      \
    PyObject* prefix##_exception;                                                                                      \
    PyObject* prefix##_exception_tb;                                                                                   \
    PyObject* prefix##_result;                                                                                         \
    PyObject* prefix##_source_tb;                                                                                      \
    PyObject* prefix##_cancel_msg;                                                                                     \
    fut_state prefix##_state;                                                                                          \
    int prefix##_log_tb;                                                                                               \
    int prefix##_blocking;                                                                                             \
    PyObject* dict;                                                                                                    \
    PyObject* prefix##_weakreflist;                                                                                    \
    _PyErr_StackItem prefix##_cancelled_exc_state;

#elif PY_VERSION_HEX >= 0x03090000
#define FutureObj_HEAD(prefix)                                                                                         \
    PyObject_HEAD PyObject* prefix##_loop;                                                                             \
    PyObject* prefix##_callback0;                                                                                      \
    PyObject* prefix##_context0;                                                                                       \
    PyObject* prefix##_callbacks;                                                                                      \
    PyObject* prefix##_exception;                                                                                      \
    PyObject* prefix##_result;                                                                                         \
    PyObject* prefix##_source_tb;                                                                                      \
    PyObject* prefix##_cancel_msg;                                                                                     \
    fut_state prefix##_state;                                                                                          \
    int prefix##_log_tb;                                                                                               \
    int prefix##_blocking;                                                                                             \
    PyObject* dict;                                                                                                    \
    PyObject* prefix##_weakreflist;                                                                                    \
    _PyErr_StackItem prefix##_cancelled_exc_state;

#else
#define FutureObj_HEAD(prefix)                                                                                         \
    PyObject_HEAD PyObject* prefix##_loop;                                                                             \
    PyObject* prefix##_callback0;                                                                                      \
    PyObject* prefix##_context0;                                                                                       \
    PyObject* prefix##_callbacks;                                                                                      \
    PyObject* prefix##_exception;                                                                                      \
    PyObject* prefix##_result;                                                                                         \
    PyObject* prefix##_source_tb;                                                                                      \
    fut_state prefix##_state;                                                                                          \
    int prefix##_log_tb;                                                                                               \
    int prefix##_blocking;                                                                                             \
    PyObject* dict;                                                                                                    \
    PyObject* prefix##_weakreflist;
#endif

    typedef struct
    {
        FutureObj_HEAD(future)
    } FutureObj;

#if PY_VERSION_HEX >= 0x030e0000
    // Python 3.14+: TaskObj includes task_node for linked-list storage
    typedef struct
    {
        FutureObj_HEAD(task) unsigned task_must_cancel : 1;
        unsigned task_log_destroy_pending : 1;
        int task_num_cancels_requested;
        PyObject* task_fut_waiter;
        PyObject* task_coro;
        PyObject* task_name;
        PyObject* task_context;
        struct llist_node task_node;
#ifdef Py_GIL_DISABLED
        // thread id of the thread where this task was created
        uintptr_t task_tid;
#endif
    } TaskObj;

    // Mirror of asyncio_state, _asyncio's module state, from Modules/_asynciomodule.c (unchanged from CPython 3.14.0
    // through 3.15.0). Only debug_offsets is read; the other fields are kept so its offset matches.
    typedef struct
    {
        PyTypeObject* FutureIterType;
        PyTypeObject* TaskStepMethWrapper_Type;
        PyTypeObject* FutureType;
        PyTypeObject* TaskType;
        PyObject* asyncio_mod;
        PyObject* context_kwname;
        PyObject* non_asyncio_tasks;
        PyObject* non_asyncio_eager_tasks;
        PyObject* iscoroutine_typecache;
        PyObject* asyncio_get_event_loop_policy; // Renamed asyncio_get_event_loop in 3.16.0a1
        PyObject* asyncio_future_repr_func;
        PyObject* asyncio_CancelledError;
        PyObject* asyncio_InvalidStateError;
        PyObject* asyncio_task_get_stack_func;
        PyObject* asyncio_task_print_stack_func;
        PyObject* asyncio_task_repr_func;
        PyObject* asyncio_iscoroutine_func;
        PyObject* traceback_extract_stack;
        uint64_t task_name_counter;
        void* debug_offsets;
    } AsyncioStateMirror;
#elif PY_VERSION_HEX >= 0x030d0000
    typedef struct
    {
        FutureObj_HEAD(task) unsigned task_must_cancel : 1;
        unsigned task_log_destroy_pending : 1;
        int task_num_cancels_requested;
        PyObject* task_fut_waiter;
        PyObject* task_coro;
        PyObject* task_name;
        PyObject* task_context;
    } TaskObj;

#elif PY_VERSION_HEX >= 0x030a0000
    typedef struct
    {
        FutureObj_HEAD(task) PyObject* task_fut_waiter;
        PyObject* task_coro;
        PyObject* task_name;
        PyObject* task_context;
        int task_must_cancel;
        int task_log_destroy_pending;
        int task_num_cancels_requested;
    } TaskObj;

#else
    typedef struct
    {
        FutureObj_HEAD(task) PyObject* task_fut_waiter;
        PyObject* task_coro;
        PyObject* task_name;
        PyObject* task_context;
        int task_must_cancel;
        int task_log_destroy_pending;
    } TaskObj;
#endif

    // ---- cr_await ----

#if PY_VERSION_HEX >= 0x030c0000
#define RESUME_QUICK INSTRUMENTED_RESUME
#endif

#if PY_VERSION_HEX < 0x030e0000
    // Copies only array_addr[index] from a remote PyObject* array. Reading the
    // top of a value stack this way costs one pointer, however deep the stack
    // read from remote memory claims to be. Returns zero on success.
    inline int copy_pyobject_array_element(uintptr_t array_addr, ssize_t index, PyObject** element)
    {
        if (index < 0 || index >= MAX_STACK_SIZE) {
            return -1;
        }

        uintptr_t offset = static_cast<uintptr_t>(index) * sizeof(PyObject*);
        if (array_addr > UINTPTR_MAX - offset) {
            return -1;
        }

        return copy_type_p(reinterpret_cast<void*>(array_addr + offset), element);
    }
#endif

#if PY_VERSION_HEX < 0x030b0000
    // Copies only the byte at index idx of a remote bytes object, after checking
    // idx against the object's size. Returns zero on success.
    inline int copy_pybytes_byte(PyObject* bytes_addr, Py_ssize_t idx, unsigned char* byte)
    {
        PyBytesObject bytes;
        if (copy_type(bytes_addr, bytes)) {
            return -1;
        }

        Py_ssize_t size = bytes.ob_base.ob_size;
        if (size < 0 || size > MAX_STRING_SIZE || idx < 0 || idx >= size) {
            return -1;
        }

        auto byte_addr = reinterpret_cast<uintptr_t>(bytes_addr) + offsetof(PyBytesObject, ob_sval) + idx;
        return copy_type_p(reinterpret_cast<void*>(byte_addr), byte);
    }
#endif

#if PY_VERSION_HEX >= 0x030f0000
    // Python 3.15+: FRAME_SUSPENDED_YIELD_FROM_LOCKED is a new frame state
    // (value 3). The enumerator exists on GIL and free-threaded builds; GIL
    // runtimes never enter it, so the check below is under Py_GIL_DISABLED.
    //
    // 3.15.0a8 also moved the awaited object on a suspended frame's data stack.
    // _SEND_GEN_FRAME gained a `null` operand in Python/bytecodes.c
    // (`receiver, null, v -- receiver, null, gen_frame`), so on a frame
    // suspended in YIELD_FROM the top slot holds PyStackRef_NULL and the
    // awaited object sits one slot below it. _PyFrame_StackPeek grew a `depth`
    // argument for this (Include/internal/pycore_interpframe.h), CPython calls
    // _PyFrame_StackPeek(&gen->gi_iframe, 2) in gen_getyieldfrom
    // (Objects/genobject.c), and the remote unwinder reads
    // stackpointer_addr - sizeof(void*) * 2
    // (Modules/_remote_debugging/asyncio.c). Reading [-1] here yields nullptr,
    // which truncates the await chain in PyGen_yf's caller.
    static_assert(FRAME_SUSPENDED_YIELD_FROM_LOCKED == 3,
                  "FRAME_SUSPENDED_YIELD_FROM_LOCKED must exist on 3.15 GIL and free-threaded");

    inline PyObject* PyGen_yf(PyGenObject* gen, PyObject* frame_addr)
    {
        if (gen->gi_frame_state != FRAME_SUSPENDED_YIELD_FROM
#ifdef Py_GIL_DISABLED
            && gen->gi_frame_state != FRAME_SUSPENDED_YIELD_FROM_LOCKED
#endif
        ) {
            return nullptr;
        }

        _PyInterpreterFrame frame;
        if (copy_type(frame_addr, frame)) {
            return nullptr;
        }

        PyCodeObject code;
        auto code_addr = reinterpret_cast<PyCodeObject*>(BITS_TO_PTR_MASKED(frame.f_executable));
        if (copy_type(code_addr, code)) {
            return nullptr;
        }

        uintptr_t frame_addr_uint = reinterpret_cast<uintptr_t>(frame_addr);
        uintptr_t localsplus_addr = frame_addr_uint + offsetof(_PyInterpreterFrame, localsplus);
        uintptr_t stackbase_addr = localsplus_addr + code.co_nlocalsplus * sizeof(_PyStackRef);

        uintptr_t stackpointer_addr = reinterpret_cast<uintptr_t>(frame.stackpointer);
        if (stackpointer_addr <= stackbase_addr) {
            return nullptr;
        }

        // The awaited object is at stackpointer[-2], so the stack must hold at
        // least two entries for the read below to be in bounds.
        int stacktop = static_cast<int>((stackpointer_addr - stackbase_addr) / sizeof(_PyStackRef));
        if (stacktop < 2 || stacktop > MAX_STACK_SIZE) {
            return nullptr;
        }

        _PyStackRef awaited_ref;
        if (copy_type(reinterpret_cast<void*>(stackpointer_addr - 2 * sizeof(_PyStackRef)), awaited_ref)) {
            return nullptr;
        }

        return BITS_TO_PTR_MASKED(awaited_ref);
    }

#elif PY_VERSION_HEX >= 0x030e0000
    // Python 3.14: Use stackpointer and _PyStackRef

    inline PyObject* PyGen_yf(PyGenObject* gen, PyObject* frame_addr)
    {
        if (gen->gi_frame_state != FRAME_SUSPENDED_YIELD_FROM) {
            return nullptr;
        }

        _PyInterpreterFrame frame;
        if (copy_type(frame_addr, frame)) {
            return nullptr;
        }

        // CPython asserts the following:
        // assert(f->stackpointer >  f->localsplus + _PyFrame_GetCode(f)->co_nlocalsplus);
        // assert(!PyStackRef_IsNull(f->stackpointer[-1]));

        // Though we have to pay the price of copying the code object, we need
        // to do this to catch the case where the stack is empty, as accessing
        // frame.stackpointer[-1] would be an undefined behavior.
        // This is necessary as frame.stacktop is removed in 3.14.
        PyCodeObject code;
        auto code_addr = reinterpret_cast<PyCodeObject*>(BITS_TO_PTR_MASKED(frame.f_executable));
        if (copy_type(code_addr, code)) {
            return nullptr;
        }

        uintptr_t frame_addr_uint = reinterpret_cast<uintptr_t>(frame_addr);
        uintptr_t localsplus_addr = frame_addr_uint + offsetof(_PyInterpreterFrame, localsplus);
        // This computes f->localsplus + code.co_nlocalsplus.
        uintptr_t stackbase_addr = localsplus_addr + code.co_nlocalsplus * sizeof(_PyStackRef);

        uintptr_t stackpointer_addr = reinterpret_cast<uintptr_t>(frame.stackpointer);
        // We want stackpointer_addr to be greater than the stackbase_addr,
        // that is, the stack is not empty.
        if (stackpointer_addr <= stackbase_addr) {
            return nullptr;
        }

        // We can also calculate stacktop and check that it is within a reasonable range.
        // Similar to 3.13's stacktop check below.
        int stacktop = (int)((stackpointer_addr - stackbase_addr) / sizeof(_PyStackRef));

        if (stacktop < 1 || stacktop > MAX_STACK_SIZE) {
            return nullptr;
        }

        // Read the top of stack directly from remote memory
        // This is equivalent to CPython's frame.stackpointer[-1].
        _PyStackRef top_ref;
        if (copy_type(reinterpret_cast<void*>(stackpointer_addr - sizeof(_PyStackRef)), top_ref)) {
            return nullptr;
        }

        // Extract PyObject* from _PyStackRef.bits
        // Per Python 3.14 release notes (gh-123923): clear LSB to recover PyObject* pointer
        return BITS_TO_PTR_MASKED(top_ref);
    }

#elif PY_VERSION_HEX >= 0x030d0000

    inline PyObject* PyGen_yf(PyGenObject* gen, PyObject* frame_addr)
    {
        if (gen->gi_frame_state != FRAME_SUSPENDED_YIELD_FROM) {
            return nullptr;
        }

        _PyInterpreterFrame frame;
        if (copy_type(frame_addr, frame)) {
            return nullptr;
        }

        if (frame.stacktop < 1 || frame.stacktop > MAX_STACK_SIZE) {
            return nullptr;
        }

        // The top of the stack is localsplus[frame.stacktop - 1].
        auto localsplus_addr = reinterpret_cast<uintptr_t>(frame_addr) + offsetof(_PyInterpreterFrame, localsplus);
        PyObject* top = nullptr;
        if (copy_pyobject_array_element(localsplus_addr, frame.stacktop - 1, &top)) {
            return nullptr;
        }

        return top;
    }

#elif PY_VERSION_HEX >= 0x030b0000

    inline PyObject* PyGen_yf(PyGenObject* gen, PyObject* frame_addr)
    {
        PyObject* yf = NULL;

        if (gen->gi_frame_state < FRAME_CLEARED) {
            if (gen->gi_frame_state == FRAME_CREATED)
                return NULL;

            _PyInterpreterFrame frame;
            if (copy_type(frame_addr, frame))
                return NULL;

            _Py_CODEUNIT next;
#if PY_VERSION_HEX >= 0x030d0000
            if (copy_type(frame.instr_ptr, next))
#else
            if (copy_type(frame.prev_instr + 1, next))
#endif
                return NULL;
            if (!(_Py_OPCODE(next) == RESUME || _Py_OPCODE(next) == RESUME_QUICK) || _Py_OPARG(next) < 2)
                return NULL;

            if (frame.stacktop < 1 || frame.stacktop > MAX_STACK_SIZE)
                return NULL;

            // The top of the stack is localsplus[frame.stacktop - 1].
            auto localsplus_addr = reinterpret_cast<uintptr_t>(frame_addr) + offsetof(_PyInterpreterFrame, localsplus);
            if (copy_pyobject_array_element(localsplus_addr, frame.stacktop - 1, &yf)) {
                return NULL;
            }
        }

        return yf;
    }

#elif PY_VERSION_HEX >= 0x030a0000
    inline PyObject* PyGen_yf(PyGenObject* Py_UNUSED(gen), PyObject* frame_addr)
    {
        PyObject* yf = NULL;
        PyFrameObject* f = (PyFrameObject*)frame_addr;

        if (f) {
            PyFrameObject frame;
            if (copy_type(f, frame))
                return NULL;

            if (frame.f_lasti < 0)
                return NULL;

            PyCodeObject code;
            if (copy_type(frame.f_code, code))
                return NULL;

            Py_ssize_t idx = (frame.f_lasti + 1) * sizeof(_Py_CODEUNIT);
            unsigned char next_opcode = 0;
            if (copy_pybytes_byte(code.co_code, idx, &next_opcode))
                return NULL;

            if (next_opcode != YIELD_FROM)
                return NULL;

            ssize_t nvalues = frame.f_stackdepth;
            if (nvalues < 1 || nvalues > MAX_STACK_SIZE)
                return NULL;

            // The top of the stack is f_valuestack[nvalues - 1].
            if (copy_pyobject_array_element(reinterpret_cast<uintptr_t>(frame.f_valuestack), nvalues - 1, &yf))
                return NULL;
        }

        return yf;
    }

#else
    inline PyObject* PyGen_yf(PyGenObject* Py_UNUSED(gen), PyObject* frame_addr)
    {
        PyObject* yf = NULL;
        PyFrameObject* f = (PyFrameObject*)frame_addr;

        if (frame_addr == NULL)
            return NULL;

        PyFrameObject frame;
        if (copy_type(f, frame))
            return NULL;

        if (frame.f_stacktop) {
            if (frame.f_lasti < 0)
                return NULL;

            PyCodeObject code;
            if (copy_type(frame.f_code, code))
                return NULL;

            Py_ssize_t idx = frame.f_lasti + sizeof(_Py_CODEUNIT);
            unsigned char next_opcode = 0;
            if (copy_pybytes_byte(code.co_code, idx, &next_opcode))
                return NULL;

            if (next_opcode != YIELD_FROM)
                return NULL;

            if (copy_type(frame.f_stacktop - 1, yf))
                return NULL;
        }

        return yf;
    }
#endif
}
