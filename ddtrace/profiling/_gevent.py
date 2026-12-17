import sys
from types import FrameType
import typing as t

import gevent
from gevent import thread
import gevent.greenlet
from gevent.greenlet import Greenlet as _Greenlet
import gevent.hub
from gevent.monkey import get_original
from greenlet import gettrace
from greenlet import greenlet
from greenlet import settrace

from ddtrace.internal import forksafe
from ddtrace.internal.datadog.profiling import stack
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)


# Original objects
_gevent_hub_spawn_raw: t.Callable[..., _Greenlet] = gevent.hub.spawn_raw
_gevent_joinall: t.Callable[..., t.Sequence[_Greenlet]] = gevent.joinall
_gevent_wait: t.Callable[..., t.Any] = gevent.wait
_gevent_iwait: t.Callable[..., t.Any] = gevent.iwait
_get_native_thread_ident: t.Callable[[], int] = get_original("_thread", "get_ident")

TraceCallback = t.Callable[[str, t.Any], object]

# Global package state
_tracked_greenlets: set[int] = set()
_original_greenlet_tracers: dict[int, t.Optional[TraceCallback]] = {}
# When another tracer is installed on top of ours, unpatch cannot remove ours from
# the chain, so the tracer only forwards events while this is False.
_greenlet_tracer_enabled: bool = False
_greenlet_parent_map: dict[int, int] = {}
# The children linked to each parent in _greenlet_parent_map. A parent has an entry only while it has children.
_parent_greenlet_children: dict[int, set[int]] = {}

FRAME_NOT_SET: bool = False  # Sentinel for when the frame is not set


@forksafe.register
def _reset_after_fork() -> None:
    # Native greenlet state is cleared in the child, so greenlets must be tracked and linked again.
    _tracked_greenlets.clear()
    _greenlet_parent_map.clear()
    _parent_greenlet_children.clear()

    # A new thread could reuse the id of a thread that is gone.
    current_thread_ident: int = _get_native_thread_ident()
    for thread_ident in [_ for _ in _original_greenlet_tracers if _ != current_thread_ident]:
        del _original_greenlet_tracers[thread_ident]


class GreenletTrackingError(Exception):
    """Exception raised when a greenlet cannot be tracked."""

    pass


def track_gevent_greenlet(gl: _Greenlet, _from_tracer: bool = False) -> _Greenlet:
    greenlet_id: int = thread.get_ident(gl)
    frame: t.Union[FrameType, bool, None] = FRAME_NOT_SET

    try:
        stack.track_greenlet(greenlet_id, gl.name or type(gl).__qualname__, frame)
    except AttributeError as e:
        raise GreenletTrackingError("Cannot track greenlet with no name attribute") from e
    except Exception as e:
        raise GreenletTrackingError("Cannot track greenlet") from e

    # Set up rawlink for automatic untracking on greenlet completion, but only
    # when called outside the greenlet tracer. Calling rawlink from inside the
    # tracer is unsafe: during a greenlet switch the gevent Greenlet.dead
    # property can incorrectly return True (due to __started_but_aborted()),
    # which causes rawlink to immediately schedule _notify_links. That fires
    # ALL registered callbacks -- including the pool's _discard -- removing the
    # greenlet from the pool while it is still alive.  This breaks gunicorn's
    # graceful-shutdown logic which checks pool.free_count() == pool.size.
    if not _from_tracer:
        try:
            gl.rawlink(untrack_greenlet)
        except AttributeError:
            # This greenlet cannot be linked (e.g. the Hub)
            pass
        except Exception as e:
            raise GreenletTrackingError("Cannot link greenlet for untracking") from e

    _tracked_greenlets.add(greenlet_id)

    return gl


def record_greenlet_switch(
    origin_id: int,
    origin_frame: t.Union[FrameType, bool, None],
    target_id: int,
    target_frame: t.Union[FrameType, bool, None],
    update_target_frame: bool,
) -> None:
    _tracked_greenlets.add(origin_id)
    if update_target_frame:
        _tracked_greenlets.add(target_id)
    stack.record_greenlet_switch(origin_id, origin_frame, target_id, target_frame, update_target_frame)


def _python_greenlet_tracer(event: str, args: t.Any) -> None:
    # Only used when the compiled tracer in _gevent_tracer is not available.
    # Greenlets that already exist when profiling is enabled are discovered lazily.
    # We only start tracking them once a post-patch "switch"/"throw" event is observed.
    # A greenlet that exits before switching again may not be tracked.
    if _greenlet_tracer_enabled and event in {"switch", "throw"}:
        # This tracer function runs in the context of the target
        # Local annotations rather than t.cast: they cost nothing at runtime, and this runs on every switch.
        origin: _Greenlet
        target: _Greenlet
        origin, target = args

        if (origin_id := thread.get_ident(origin)) not in _tracked_greenlets:
            try:
                track_gevent_greenlet(origin, _from_tracer=True)
            except GreenletTrackingError:
                # Not something that we can track
                pass

        if (target_id := thread.get_ident(target)) not in _tracked_greenlets:
            # This is likely the hub. We take this chance to track it.
            try:
                track_gevent_greenlet(target, _from_tracer=True)
            except GreenletTrackingError:
                # Not something that we can track
                pass

        try:
            # If this is being set to None, it means the greenlet is likely
            # finished. We use the sentinel again to signal this.
            origin_frame: t.Union[FrameType, bool, None] = origin.gr_frame or FRAME_NOT_SET
            # We don't want to wipe the frame of a parent greenlet because
            # we need to unwind it. We definitely know it is still running
            # so if we allow the tracer to set its tracked frame to None,
            # we won't be able to unwind the full stack.
            record_greenlet_switch(
                origin_id,
                origin_frame,
                target_id,
                target.gr_frame,  # This is None for the running target.
                target_id not in _parent_greenlet_children,
            )
        except KeyError:
            # TODO: Log missing greenlet
            pass

        # For greenlets tracked via the tracer (without rawlink), detect
        # completion using the C-level greenlet.dead descriptor directly
        # (greenlet.dead.__get__) instead of the gevent Greenlet.dead property.
        #
        # Why this is necessary:
        #   gevent.Greenlet overrides the C-level ``dead`` property and adds an
        #   ``__started_but_aborted()`` check. That check looks at whether
        #   ``_start_event.pending`` is False and ``_start_event`` has not yet
        #   been set to ``_start_completed_event``. During the greenlet bootstrap
        #   phase -- after the event loop consumes the start callback (setting
        #   pending=False) but before ``run()`` sets ``_start_event =
        #   _start_completed_event`` -- this returns a false True, making
        #   gevent's ``Greenlet.dead`` incorrectly report the greenlet as dead.
        #
        #   The C-level ``greenlet.dead`` (``started and not active``) has no
        #   such window: the ``active`` flag is managed by the C stack-switching
        #   machinery and is only cleared when the greenlet truly finishes.
        #
        # See also: https://github.com/gevent/gevent/pull/2166 (upstream fix)
        #
        # greenlet.dead.__get__ is a C-level tp_getset descriptor.
        # Any unhandled exception here causes the greenlet runtime to silently
        # uninstall this tracer (see greenlet's TGreenlet.cpp g_calltrace and
        # test_tracing.py::test_b_exception_disables_tracing). We catch
        # Exception broadly because the C extension can raise arbitrary
        # exception types.
        try:
            if origin_id in _tracked_greenlets and greenlet.dead.__get__(origin):
                _untrack_greenlet_by_id(origin_id)
        except Exception:  # nosec B110
            pass

    if (original_tracer := _original_greenlet_tracers.get(_get_native_thread_ident())) is not None:
        original_tracer(event, args)


greenlet_tracer: TraceCallback
try:
    from ddtrace.profiling import _gevent_tracer
except ImportError:
    log.debug("[profiling] failed to import the compiled greenlet tracer", exc_info=True)
    _gevent_tracer = None  # type: ignore[assignment]
    greenlet_tracer = _python_greenlet_tracer
else:
    _gevent_tracer.bind(sys.modules[__name__], greenlet.dead)
    greenlet_tracer = _gevent_tracer.greenlet_tracer


def _untrack_greenlet_by_id(greenlet_id: int) -> None:
    """Untrack a greenlet by its ID. Idempotent."""
    if greenlet_id not in _tracked_greenlets:
        return
    # The native untrack also removes the native link to the parent.
    stack.untrack_greenlet(greenlet_id)
    _tracked_greenlets.discard(greenlet_id)
    _forget_parent_link(greenlet_id)
    if (children := _parent_greenlet_children.pop(greenlet_id, None)) is not None:
        # The greenlet finished while greenlets that it joined still run (e.g. the join timed out).
        for child_id in list(children):
            _greenlet_parent_map.pop(child_id, None)
            stack.unlink_greenlet(child_id)


def _forget_parent_link(greenlet_id: int) -> None:
    """Remove the Python-side link from a greenlet to its parent, if any."""
    if (parent_id := _greenlet_parent_map.pop(greenlet_id, None)) is not None:
        if (siblings := _parent_greenlet_children.get(parent_id)) is not None:
            siblings.discard(greenlet_id)
            if not siblings:
                _parent_greenlet_children.pop(parent_id, None)


def untrack_greenlet(gl: _Greenlet) -> None:
    _untrack_greenlet_by_id(thread.get_ident(gl))


def link_greenlets(greenlet_id: int, parent_id: int) -> None:
    # Links are only removed when the greenlet is untracked, so an untracked greenlet (one that has
    # finished, or that never switched since profiling started) would keep its link forever.
    # A greenlet that has finished but is still tracked is untracked, and unlinked, shortly after.
    if greenlet_id not in _tracked_greenlets:
        return
    stack.link_greenlets(greenlet_id, parent_id)
    # A greenlet joined again (e.g. after a join timed out) moves to its new parent.
    _forget_parent_link(greenlet_id)
    _greenlet_parent_map[greenlet_id] = parent_id
    _parent_greenlet_children.setdefault(parent_id, set()).add(greenlet_id)


def _link_joined_greenlet(gl: _Greenlet, parent_id: int) -> None:
    """Link a greenlet that is about to be joined to the greenlet that joins it."""
    greenlet_id: int = thread.get_ident(gl)
    # A greenlet started with start() is only tracked once it switches, so track it now to keep the
    # link. A greenlet is true only while it is started and has not finished: one that has finished
    # stays untracked so that it is not linked.
    if greenlet_id not in _tracked_greenlets and gl:
        try:
            track_gevent_greenlet(gl)
        except GreenletTrackingError:
            pass
    link_greenlets(greenlet_id, parent_id)


class Greenlet(_Greenlet):  # type: ignore[misc]
    @classmethod
    def spawn(cls, *args: t.Any, **kwargs: t.Any) -> _Greenlet:
        greenlet = super().spawn(*args, **kwargs)
        try:
            return track_gevent_greenlet(greenlet)
        except GreenletTrackingError:
            # If we cannot track the greenlet, we just return it as is.
            return greenlet

    @classmethod
    def spawn_later(cls, *args: t.Any, **kwargs: t.Any) -> _Greenlet:
        greenlet = super().spawn_later(*args, **kwargs)
        try:
            return track_gevent_greenlet(greenlet)
        except GreenletTrackingError:
            return greenlet

    def join(self, *args: t.Any, **kwargs: t.Any) -> None:
        origin_id: int = thread.get_ident(gevent.getcurrent())

        _link_joined_greenlet(self, origin_id)

        super().join(*args, **kwargs)


def wrap_spawn(original: t.Callable[..., _Greenlet]) -> t.Callable[..., _Greenlet]:
    def _(*args: t.Any, **kwargs: t.Any) -> _Greenlet:
        greenlet = original(*args, **kwargs)
        try:
            return track_gevent_greenlet(greenlet)
        except GreenletTrackingError:
            return greenlet

    return _


def joinall(greenlets: t.Sequence[_Greenlet], *args: t.Any, **kwargs: t.Any) -> t.Sequence[_Greenlet]:
    # This is a wrapper around gevent.joinall to track the greenlets
    # that are being joined.
    current_greenlet = gevent.getcurrent()
    # NOTE: We specifically use `type(...) is ...` here instead of
    # `isinstance`, as gevent.Greenlet inherits from the low level
    # C `greenlet` class, so isinstance would be True for every
    # greenlet type.
    if type(current_greenlet) is greenlet:
        current_greenlet = gevent.hub.get_hub()
    current_greenlet_id: int = thread.get_ident(current_greenlet)
    for g in greenlets:
        _link_joined_greenlet(g, current_greenlet_id)
    return _gevent_joinall(greenlets, *args, **kwargs)


def wait_wrapper(original: t.Callable[..., t.Any]) -> t.Callable[..., t.Any]:
    def _(*args: t.Any, **kwargs: t.Any) -> t.Any:
        try:
            objects = args[0]
        except IndexError:
            objects = kwargs.get("objects")

        if objects is None:
            objects = []

        if greenlets := [_ for _ in objects if isinstance(_, (greenlet, gevent.Greenlet))]:
            current_greenlet = gevent.getcurrent()
            if type(current_greenlet) is greenlet:
                current_greenlet = gevent.hub.get_hub()
            current_greenlet_id: int = thread.get_ident(current_greenlet)
            for g in greenlets:
                _link_joined_greenlet(g, current_greenlet_id)

        return original(*args, **kwargs)

    return _


def get_current_greenlet_task() -> tuple[t.Optional[int], t.Optional[str], t.Optional[FrameType]]:
    current_greenlet = gevent.getcurrent()
    task_id = thread.get_ident(current_greenlet)
    # Import locally to avoid eager import order interactions.
    from ddtrace.profiling import _threading

    task_name = _threading.get_thread_name(task_id)
    frame = t.cast(t.Optional[FrameType], current_greenlet.gr_frame)
    return task_id, task_name, frame


def patch() -> None:
    global _greenlet_tracer_enabled

    # Patch the spawn method to track greenlets.
    gevent.Greenlet = gevent.greenlet.Greenlet = Greenlet
    gevent.spawn = Greenlet.spawn
    gevent.spawn_later = Greenlet.spawn_later
    gevent.joinall = joinall
    gevent.wait = wait_wrapper(_gevent_wait)
    gevent.iwait = wait_wrapper(_gevent_iwait)

    gevent.hub.spawn_raw = wrap_spawn(_gevent_hub_spawn_raw)

    # Greenlet trace functions are per native thread, so install ours in every
    # thread that calls patch, but only once per thread to avoid chaining to itself.
    # If a tracer installed after ours is on top, ours is still in its chain.
    thread_ident: int = _get_native_thread_ident()
    if gettrace() is not greenlet_tracer and thread_ident not in _original_greenlet_tracers:
        _original_greenlet_tracers[thread_ident] = t.cast(t.Optional[TraceCallback], settrace(greenlet_tracer))

    _greenlet_tracer_enabled = True
    if _gevent_tracer is not None:
        _gevent_tracer.set_enabled(True)


def unpatch() -> None:
    global _greenlet_tracer_enabled

    _greenlet_tracer_enabled = False
    if _gevent_tracer is not None:
        _gevent_tracer.set_enabled(False)

    gevent.Greenlet = gevent.greenlet.Greenlet = _Greenlet
    gevent.spawn = _Greenlet.spawn
    gevent.spawn_later = _Greenlet.spawn_later
    gevent.joinall = _gevent_joinall
    gevent.wait = _gevent_wait
    gevent.iwait = _gevent_iwait

    gevent.hub.spawn_raw = _gevent_hub_spawn_raw

    # NOTE: gettrace only exposes the "top" of the trace chain, so we can
    # only uninstall our tracer if no other tracer was installed after it.
    # This is fine because we have _greenlet_tracer_enabled that effectively
    # makes our tracer a pass-through when it is supposed to have been uninstalled.
    # In that case, we also leave the entry in the map to prevent a later patch
    # from installing our tracer again on top of the chain.
    if gettrace() is greenlet_tracer:
        settrace(_original_greenlet_tracers.pop(_get_native_thread_ident(), None))
