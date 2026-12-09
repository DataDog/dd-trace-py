// This file is part of "echion" which is released under MIT.
//
// Copyright (c) 2023 Gabriele N. Tornetta <phoenix1987@gmail.com>.

#pragma once

#define PY_SSIZE_T_CLEAN

#define Py_BUILD_CORE
#include <Python.h>

#if PY_VERSION_HEX >= 0x03090000
#if defined __GNUC__ && defined HAVE_STD_ATOMIC
#undef HAVE_STD_ATOMIC
#endif
#include <internal/pycore_interp.h>
#endif

#include <functional>

#include <echion/state.h>
#include <echion/vm.h>

class InterpreterInfo
{
  public:
    PyInterpreterState* interp = nullptr;
    int64_t id = 0;
    void* tstate_head = NULL;
    void* next = NULL;
#if PY_VERSION_HEX >= 0x030e0000
    uint64_t code_object_generation = 0;
#endif
};

// Reasons an interpreter list walk stopped early or skipped an interpreter. Failed field reads are not counted here;
// copy_memory counts them in g_copy_memory_error_count.
struct InterpreterWalkStats
{
    // The walk stopped because an id was not below the previous one (cycle or corrupted list).
    size_t cycle_count = 0;
    // An interpreter with id 0 and a non-NULL next was skipped because it is still being initialised.
    size_t uninitialised_count = 0;
    // The walk stopped at the interpreter limit with interpreters left in the list.
    size_t limit_count = 0;
};

// Adds this walk's early stops and skips to stats.
[[nodiscard]] bool
for_each_interp(_PyRuntimeState* runtime,
                const std::function<void(InterpreterInfo& interp)>& callback,
                InterpreterWalkStats& stats);
