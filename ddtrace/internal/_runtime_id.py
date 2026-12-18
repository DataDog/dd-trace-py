import logging
import typing as t
import uuid

from ddtrace.internal.logger import logger_name
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_METHOD
from ddtrace.internal.serverless import MICROVM_RUN_HOOK_PATH
from ddtrace.internal.serverless import in_aws_lambda_microvm
from ddtrace.internal.settings import env

from . import forksafe


log = logging.getLogger(logger_name(__name__))


__all__ = [
    "get_ancestor_runtime_id",
    "get_process_role",
    "get_runtime_id",
    "get_parent_runtime_id",
    "get_runtime_propagation_envs",
    "maybe_refresh_identity",
    "refresh_identity",
    "register_snapstart_restore_hook",
]


_ENV_ROOT_SESSION_ID = "_DD_ROOT_PY_SESSION_ID"
_ENV_PARENT_SESSION_ID = "_DD_PARENT_PY_SESSION_ID"


def _generate_runtime_id() -> str:
    return uuid.uuid4().hex


_RUNTIME_ID: str = _generate_runtime_id()
# Seeded from env vars when this process was spawned (multiprocessing spawn/forkserver).
# For fork-based processes these are set by _set_runtime_id() via the forksafe hook.
_ANCESTOR_RUNTIME_ID: t.Optional[str] = env.get(_ENV_ROOT_SESSION_ID)
_PARENT_RUNTIME_ID: t.Optional[str] = env.get(_ENV_PARENT_SESSION_ID)
# IMPORTANT: Do not change t.Set to set until minimum Python version is 3.11+
# Module-level set[...] in Python 3.10 affects import timing. See packages.py for details.
_ON_RUNTIME_ID_CHANGE: t.Set[t.Callable[[str], None]] = set()  # noqa: UP006
_ON_RUNTIME_IDENTITY_REFRESH: t.Set[t.Callable[[str], None]] = set()  # noqa: UP006


def on_runtime_id_change(cb: t.Callable[[str], None]) -> None:
    """Register a callback to be called when the runtime ID changes.

    This can happen after a fork.
    """
    global _ON_RUNTIME_ID_CHANGE
    _ON_RUNTIME_ID_CHANGE.add(cb)


def on_runtime_identity_refresh(cb: t.Callable[[str], None]) -> None:
    """Register a callback to be called after an explicit runtime identity refresh.

    This is separate from the fork callback because a logical runtime replacement
    must not be treated as a child process or update the fork lineage.
    """
    global _ON_RUNTIME_IDENTITY_REFRESH
    _ON_RUNTIME_IDENTITY_REFRESH.add(cb)


def remove_runtime_identity_refresh(cb: t.Callable[[str], None]) -> None:
    """Unregister a callback for explicit runtime identity refreshes."""
    _ON_RUNTIME_IDENTITY_REFRESH.discard(cb)


def _notify_runtime_id_callbacks(callbacks: t.Set[t.Callable[[str], None]]) -> None:  # noqa: UP006
    for cb in list(callbacks):
        try:
            cb(_RUNTIME_ID)
        except Exception:
            log.exception("Exception ignored in runtime ID callback %r", cb)


def _notify_runtime_identity_refresh_callbacks(*, raise_on_error: bool = False) -> None:  # noqa: UP006
    # Direct refresh callers keep subscriber failures isolated so every component gets
    # a chance to rebuild.
    for cb in list(_ON_RUNTIME_IDENTITY_REFRESH):
        if raise_on_error:
            cb(_RUNTIME_ID)
            continue
        try:
            cb(_RUNTIME_ID)
        except Exception:
            log.exception("Exception ignored in runtime ID callback %r", cb)


def _refresh_runtime_id() -> None:
    global _RUNTIME_ID

    _RUNTIME_ID = _generate_runtime_id()
    _notify_runtime_id_callbacks(_ON_RUNTIME_ID_CHANGE)


@forksafe.register
def _set_runtime_id() -> None:
    global _RUNTIME_ID, _ANCESTOR_RUNTIME_ID, _PARENT_RUNTIME_ID

    # Save the runtime ID of the common ancestor of all processes.
    if _ANCESTOR_RUNTIME_ID is None:
        _ANCESTOR_RUNTIME_ID = _RUNTIME_ID

    _PARENT_RUNTIME_ID = _RUNTIME_ID
    _refresh_runtime_id()


def refresh_identity(raise_on_error: bool = False) -> None:
    """Regenerate the runtime ID without recording fork lineage.

    Unlike a fork, this does not update _PARENT_RUNTIME_ID / _ANCESTOR_RUNTIME_ID:
    the previous runtime ID was not a real parent process, so recording it there
    would make get_process_role() and friends misreport a fork lineage that never
    existed. Use this when a new logical process instance is created by a mechanism
    other than fork().
    """
    # This is an opt-in lifecycle path: non-MicroVM processes do not call it from
    # ordinary request handling, so their runtime-ID and fork behavior is unchanged.
    # Notify consumers that only need the new ID first. The explicit refresh
    # callbacks below are for components that must rebuild restore-sensitive
    # state, which is different from the fork handling in _set_runtime_id().
    _refresh_runtime_id()
    _notify_runtime_identity_refresh_callbacks(raise_on_error=raise_on_error)


# Multiple request layers can observe the same /run hook. Refresh identity once per
# process so a single logical MicroVM instance gets one runtime-id rotation.
_IDENTITY_REFRESH_HOOK_REFRESHED = forksafe.Event()
_IDENTITY_REFRESH_HOOK_REFRESH_LOCK = forksafe.Lock()


def maybe_refresh_identity(method: t.Optional[str], path: t.Optional[str]) -> None:
    """Call refresh_identity() if this request is the AWS Lambda MicroVM /run hook."""
    # The listener stays installed for the process lifetime, so check completion first.
    if _IDENTITY_REFRESH_HOOK_REFRESHED.is_set():
        return
    if not in_aws_lambda_microvm():
        return
    if method != MICROVM_RUN_HOOK_METHOD or path != MICROVM_RUN_HOOK_PATH:
        return

    with _IDENTITY_REFRESH_HOOK_REFRESH_LOCK:
        if _IDENTITY_REFRESH_HOOK_REFRESHED.is_set():
            return
        # /run reaches a process once, so there is no retry: callback failures are logged and
        # each consumer compares its state with get_runtime_id() to rebuild itself.
        refresh_identity()
        _IDENTITY_REFRESH_HOOK_REFRESHED.set()


def _refresh_identity_after_restore() -> None:
    # An exception from an after-restore hook fails the restore, so never let one escape.
    try:
        refresh_identity()
    except Exception:
        log.warning("Failed to refresh the runtime identity after a SnapStart restore", exc_info=True)


def register_snapstart_restore_hook() -> bool:
    """Run refresh_identity() after each AWS Lambda SnapStart restore.

    Every execution environment restored from one snapshot starts with the runtime ID generated
    during the snapshotted initialization, so each must generate its own. Returns whether the hook
    was registered.
    """
    # snapshot_restore_py is provided by the Lambda managed Python runtimes, the only ones SnapStart
    # supports, and does not exist anywhere else, so import it only when SnapStart is in use. It is
    # missing only when a SnapStart environment is emulated, for example in tests.
    try:
        from snapshot_restore_py import register_after_restore
    except ImportError:
        log.debug("snapshot_restore_py is not available, so the runtime ID will not be refreshed after a restore")
        return False
    register_after_restore(_refresh_identity_after_restore)
    return True


def get_runtime_id() -> str:
    """Return a unique string identifier for this runtime.

    Do not store this identifier as it can change when, e.g., the process forks.
    """
    return _RUNTIME_ID


def get_ancestor_runtime_id() -> t.Optional[str]:
    """Return the runtime ID of the common ancestor of this process.

    Once this value is set (this will happen after a fork) it will not change
    for the lifetime of the process. This function returns ``None`` for the
    ancestor process.
    """
    return _ANCESTOR_RUNTIME_ID


def get_parent_runtime_id() -> t.Optional[str]:
    """Return the runtime ID of the parent process.

    Set after a fork or when seeded from the ``_DD_PARENT_PY_SESSION_ID`` environment
    variable (multiprocessing spawn/forkserver). Returns ``None`` in the root process.
    """
    return _PARENT_RUNTIME_ID


def get_process_role() -> t.Optional[str]:
    """Return the role of this process in a forking framework.

    Returns ``'worker'`` if this process was forked from a parent (or spawned
    as a child via multiprocessing), ``'main'`` if this process has forked
    worker children, or ``None`` for a single-process application.
    """
    if _PARENT_RUNTIME_ID is not None:
        return "worker"
    if forksafe.has_forked():
        return "main"
    return None


def get_runtime_propagation_envs() -> dict[str, str]:
    """Return session lineage env vars to inject into child process environments.

    These vars allow exec-based child processes (subprocess, multiprocessing spawn)
    to reconstruct the process lineage without relying on fork inheritance.
    """
    ancestor = get_ancestor_runtime_id()
    current = get_runtime_id()
    session_vars: dict[str, str] = {_ENV_ROOT_SESSION_ID: ancestor if ancestor is not None else current}
    if current is not None:
        session_vars[_ENV_PARENT_SESSION_ID] = current
    return session_vars
