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

// Records this walk's early stops and skips in the interpreter_walk_* ProfilerStats counters. Failed field reads are
// counted by copy_memory instead.
[[nodiscard]] bool
for_each_interp(_PyRuntimeState* runtime, const std::function<void(InterpreterInfo& interp)>& callback);
