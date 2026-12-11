// remove_all needs CPython list internals and free-threaded atomics. Keep that out of
// the shared header so other extensions can include gc_callbacks.hpp without Py_BUILD_CORE.

#define Py_BUILD_CORE
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#if defined(Py_GIL_DISABLED)
#include <internal/pycore_pyatomic_ft_wrappers.h>
#endif

#include "gc_callbacks.hpp"

namespace Datadog::gc_callbacks {

Py_ssize_t
remove_all(PyObject* callbacks, PyObject* callback) noexcept
{
    Py_ssize_t removed = 0;
    auto* list = reinterpret_cast<PyListObject*>(callbacks);

#if PY_VERSION_HEX >= 0x030d0000
    Py_BEGIN_CRITICAL_SECTION(callbacks);
#endif

    // Compact keepers in place under this one critical section. Do not call
    // PySequence_DelItem: on 3.13 free-threaded that re-enters the list lock and
    // suspends this section, so another thread can shift indexes and we can delete
    // the wrong entry. Stores match CPython list_ass_item_lock_held (FT atomics +
    // Py_SET_SIZE). Clear the vacated tail before dropping the section so a later
    // append cannot trip over stale pointers while we DECREF. Every removed slot is
    // callback by identity, so we drop that many references after the section ends
    // (caller still holds its own).
    PyObject** items = list->ob_item;
    const Py_ssize_t size = Py_SIZE(list);
    Py_ssize_t write = 0;
    for (Py_ssize_t read = 0; read < size; ++read) {
        PyObject* item = items[read];
        if (item == callback) {
            ++removed;
            continue;
        }
        if (write != read) {
#if defined(Py_GIL_DISABLED)
            FT_ATOMIC_STORE_PTR_RELAXED(items[write], item);
#else
            items[write] = item;
#endif
        }
        ++write;
    }
    if (removed > 0) {
        for (Py_ssize_t i = write; i < size; ++i) {
#if defined(Py_GIL_DISABLED)
            FT_ATOMIC_STORE_PTR_RELAXED(items[i], nullptr);
#else
            items[i] = nullptr;
#endif
        }
        Py_SET_SIZE(list, write);
    }

#if PY_VERSION_HEX >= 0x030d0000
    Py_END_CRITICAL_SECTION();
#endif

    for (Py_ssize_t i = 0; i < removed; ++i) {
        Py_DECREF(callback);
    }
    return removed;
}

} // namespace Datadog::gc_callbacks
