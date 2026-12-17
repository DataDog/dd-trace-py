"""Greenlet switch tracer of the stack profiler.

This is the compiled version of ddtrace.profiling._gevent._python_greenlet_tracer, which that module only uses when
this one cannot be imported. The state stays in ddtrace.profiling._gevent: bind() receives the same objects, so the
tracer and the rest of that module share them.
"""
from cpython.long cimport PyLong_FromVoidPtr
from cpython.pythread cimport PyThread_get_thread_ident


cdef extern from *:
    """
    /* Call a descriptor's getter, e.g. the C-level greenlet.dead property, without the attribute lookup. */
    static PyObject* dd_gevent_tracer_descr_get(PyObject* descr, PyObject* obj)
    {
        descrgetfunc get = Py_TYPE(descr)->tp_descr_get;
        if (get == NULL) {
            PyErr_SetString(PyExc_TypeError, "not a descriptor");
            return NULL;
        }
        return get(descr, obj, (PyObject*)Py_TYPE(obj));
    }
    """
    object dd_gevent_tracer_descr_get(object descr, object obj)


cdef bint _enabled = False

# Bound by bind(), from ddtrace.profiling._gevent.
cdef set _tracked_greenlets = None
cdef dict _original_greenlet_tracers = None
cdef dict _parent_greenlet_children = None
cdef dict _gevent_globals = None
cdef object _record_greenlet_switch = None
cdef object _greenlet_dead = None
cdef object _frame_not_set = False


def bind(gevent_module, greenlet_dead):
    """Share the state and the helpers of ddtrace.profiling._gevent with the tracer."""
    global _tracked_greenlets, _original_greenlet_tracers, _parent_greenlet_children, _gevent_globals
    global _record_greenlet_switch, _greenlet_dead, _frame_not_set
    _tracked_greenlets = gevent_module._tracked_greenlets
    _original_greenlet_tracers = gevent_module._original_greenlet_tracers
    _parent_greenlet_children = gevent_module._parent_greenlet_children
    _frame_not_set = gevent_module.FRAME_NOT_SET
    # track_gevent_greenlet, GreenletTrackingError and _untrack_greenlet_by_id are looked up when they are needed,
    # as the Python tracer does: they are only called the first and the last time that a greenlet switches.
    _gevent_globals = vars(gevent_module)
    # When the native module failed to load, it has no functions, and the tracer records nothing.
    _record_greenlet_switch = getattr(gevent_module.stack, "record_greenlet_switch", None)
    _greenlet_dead = greenlet_dead


def set_enabled(bint enabled):
    global _enabled
    _enabled = enabled


cdef inline object _greenlet_ident(object gl):
    # gevent.thread.get_ident(gl) is id(gl) for any greenlet that is not None, which is what this returns.
    return PyLong_FromVoidPtr(<void*>gl)


cdef int _track_from_tracer(object gl) except -1:
    try:
        _gevent_globals["track_gevent_greenlet"](gl, _from_tracer=True)
    except _gevent_globals["GreenletTrackingError"]:
        # Not something that we can track
        pass
    return 0


cdef int _record_switch(object args) except -1:
    # This tracer function runs in the context of the target
    origin, target = args

    origin_id = _greenlet_ident(origin)
    if origin_id not in _tracked_greenlets:
        _track_from_tracer(origin)

    target_id = _greenlet_ident(target)
    if target_id not in _tracked_greenlets:
        # This is likely the hub. We take this chance to track it.
        _track_from_tracer(target)

    try:
        # If this is being set to None, it means the greenlet is likely finished. We use the sentinel again to
        # signal this.
        origin_frame = origin.gr_frame or _frame_not_set
        # The frame of a parent greenlet is kept, so that it can still be unwound.
        update_target_frame = target_id not in _parent_greenlet_children
        _tracked_greenlets.add(origin_id)
        if update_target_frame:
            _tracked_greenlets.add(target_id)
        _record_greenlet_switch(
            origin_id,
            origin_frame,
            target_id,
            target.gr_frame,  # This is None for the running target.
            update_target_frame,
        )
    except KeyError:
        pass

    # Greenlets tracked via the tracer have no rawlink, so detect their completion here, with the C-level
    # greenlet.dead property rather than gevent's Greenlet.dead (see _python_greenlet_tracer).
    try:
        if origin_id in _tracked_greenlets and dd_gevent_tracer_descr_get(_greenlet_dead, origin):
            _gevent_globals["_untrack_greenlet_by_id"](origin_id)
    except Exception:  # nosec B110
        pass
    return 0


def greenlet_tracer(event, args):
    # Greenlets that already exist when profiling is enabled are discovered lazily.
    # We only start tracking them once a post-patch "switch"/"throw" event is observed.
    # A greenlet that exits before switching again may not be tracked.
    if _enabled and (event == "switch" or event == "throw"):
        # Any exception raised here makes greenlet uninstall the tracer.
        try:
            _record_switch(args)
        except Exception:  # nosec B110
            pass

    # The native thread ident, as returned by the original _thread.get_ident.
    original_tracer = _original_greenlet_tracers.get(<unsigned long>PyThread_get_thread_ident())
    if original_tracer is not None:
        original_tracer(event, args)
