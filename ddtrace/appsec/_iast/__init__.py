"""IAST (Interactive Application Security Testing) analyzes code for security vulnerabilities.

To add new vulnerabilities analyzers (Taint sink) we should update `IAST_PATCH` in
`ddtrace/appsec/iast/_patch_modules.py`

Create new file with the same name: `ddtrace/appsec/iast/taint_sinks/[my_new_vulnerability].py`

Then, implement the `patch()` function and its wrappers.

In order to have the better performance, the Overhead control engine (OCE) helps us to control the overhead of our
wrapped functions. We should create a class that inherit from `ddtrace.appsec._iast.taint_sinks._base.VulnerabilityBase`
and register with ddtrace.appsec._iast._overhead_control_engine.oce.

@oce.register
class MyVulnerability(VulnerabilityBase):
    vulnerability_type = "MyVulnerability"
    evidence_type = "kind_of_Vulnerability"

Before that, we should decorate our wrappers with `wrap` method and
report the vulnerabilities with `report` method. OCE will manage the number of requests, number of vulnerabilities
to reduce the overhead.

@WeakHash.wrap
def wrapped_function(wrapped, instance, args, kwargs):
    WeakHash.report(
        evidence_value=evidence,
    )
    return wrapped(*args, **kwargs)
"""

import sys
import types

from ddtrace.appsec._iast_context import IAST_CONTEXT
from ddtrace.appsec._iast_context import is_iast_request_enabled
from ddtrace.internal import forksafe
from ddtrace.internal.logger import get_logger
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.settings.asm import config as asm_config

from ._listener import iast_listen


log = get_logger(__name__)

_IAST_TO_BE_LOADED = True
_iast_propagation_enabled = False
_fork_handler_registered = False


def _disable_iast_after_fork() -> None:
    """
    Handle IAST state after fork to prevent segmentation faults.

    This fork handler works in conjunction with the C++ pthread_atfork handler
    (registered in native.cpp) to provide complete fork-safety:

    **C++ pthread_atfork handler (automatic, runs first):**
    - Clears all taint maps (removes stale PyObject pointers from parent)
    - Resets taint_engine_context (recreates context array with fresh state)
    - Resets initializer (recreates memory pools)
    - Happens automatically for ALL forks before this Python handler runs

    **Python fork handler (this function, runs second):**
    - Detects fork type (early vs late)
    - Manages Python-level IAST_CONTEXT
    - Conditionally disables IAST for late forks (multiprocessing)

    Fork types:
    1. **Early forks (web framework workers)**: Gunicorn, uvicorn, etc. fork BEFORE
       IAST has active request contexts. Native state was reset by pthread_atfork.
       IAST remains enabled and works correctly in workers.

    2. **Late forks (multiprocessing)**: fork AFTER IAST has active contexts.
       Native state was reset by pthread_atfork, but we disable IAST in these
       processes for multiprocessing compatibility and to avoid confusion.

    Detection logic:
    - If is_iast_request_enabled() → Late fork → Disable IAST
    - If not is_iast_request_enabled() → Early fork → Keep IAST enabled

    This prevents segmentation faults in ALL fork scenarios while maintaining
    IAST coverage in web framework workers.
    """
    if not asm_config._iast_enabled:
        return

    try:
        # Note: The C++ pthread_atfork handler (in native.cpp) automatically resets
        # native state in actual fork scenarios. It clears the inherited state and
        # creates fresh instances without touching the invalid PyObject pointers.
        # We don't need to (and shouldn't) call clear_all_request_context_slots()
        # here because the C++ handler has already done the necessary cleanup.

        if not is_iast_request_enabled():
            # No active context - this is an early fork (web framework worker)
            # The C++ pthread_atfork handler has already reset native state with fresh instances.
            # IAST can continue working correctly in this child process.
            log.debug(
                "IAST fork handler: No active context (early fork/web worker). "
                "Native state auto-reset by pthread_atfork. IAST remains enabled."
            )
            # Clear Python-side context just in case
            IAST_CONTEXT.set(None)
            return

        # Active context exists - this is a late fork (multiprocessing)
        # The C++ pthread_atfork handler has already reset native state.
        # We disable IAST in these processes for consistency.
        log.debug(
            "IAST fork handler: Active context (late fork/multiprocessing). "
            "Native state auto-reset by pthread_atfork. Disabling IAST in child."
        )

        # Clear Python side: reset the context ID
        IAST_CONTEXT.set(None)

        # Disable IAST for multiprocessing compatibility
        asm_config._iast_enabled = False

    except Exception as e:
        log.debug("Error in IAST fork handler: %s", e, exc_info=True)


def _register_fork_handler() -> None:
    """
    Register the fork handler if IAST is enabled and it hasn't been registered yet.

    This is called during IAST initialization to ensure the fork handler is only
    registered once and only when IAST is actually being used.
    """
    global _fork_handler_registered

    if not _fork_handler_registered and asm_config._iast_enabled:
        forksafe.register(_disable_iast_after_fork)
        _fork_handler_registered = True
        log.debug("IAST fork safety handler registered")


def ddtrace_iast_flask_patch() -> None:
    """
    Patch the code inside the Flask main app source code file (typically "app.py") so
    Runtime Code Analysis (IAST) works also for the functions and methods defined inside it.
    This must be called on the top level or inside the `if __name__ == "__main__"`
    and must be before the `app.run()` call. It also requires `DD_IAST_ENABLED` to be
    activated.
    """
    if not asm_config._iast_enabled:
        return

    # Import inspect locally to avoid gevent compatibility issues.
    # Top-level imports of inspect can interfere with gevent's monkey patching
    # and cause sporadic worker timeouts in Gunicorn applications.
    # See ddtrace/internal/iast/product.py for detailed explanation.
    import inspect

    from ._ast.ast_patching import astpatch_module

    frame = inspect.currentframe()
    caller = frame.f_back if frame is not None else None
    del frame
    if caller is None:
        return
    module_name: object = caller.f_globals.get("__name__")
    if not isinstance(module_name, str):
        return
    module = sys.modules[module_name]
    try:
        module_path, patched_ast = astpatch_module(module)
    except Exception:
        log.debug("Unexpected exception while AST patching", exc_info=True)
        return

    if not patched_ast:
        log.debug("Main flask module not patched, probably it was not needed")
        return

    compiled_code = compile(patched_ast, module_path, "exec")
    # creating a new module environment to execute the patched code from scratch
    new_module = types.ModuleType(module_name)
    module.__dict__.clear()
    module.__dict__.update(new_module.__dict__)
    # executing the compiled code in the new module environment
    exec(compiled_code, module.__dict__)  # nosec B102


def enable_iast_propagation() -> None:
    """Add IAST AST patching in the ModuleWatchdog"""
    # DEV: These imports are here to avoid _ast.ast_patching import in the top level
    # because they are slow and affect serverless startup time

    if asm_config._iast_propagation_enabled:
        from ddtrace.appsec._iast._ast.ast_patching import _should_iast_patch
        from ddtrace.appsec._iast._loader import _exec_iast_patched_module
        from ddtrace.appsec._iast._taint_tracking import initialize_native_state
        from ddtrace.internal.security._stacktrace import get_info_frame  # noqa: F401

        global _iast_propagation_enabled
        if _iast_propagation_enabled:
            return

        log.debug("iast::instrumentation::starting IAST")
        ModuleWatchdog.register_pre_exec_module_hook(_should_iast_patch, _exec_iast_patched_module)
        _iast_propagation_enabled = True
        initialize_native_state()
        _register_fork_handler()


def disable_iast_propagation() -> None:
    """Remove IAST AST patching from the ModuleWatchdog. Only for testing proposes"""
    # DEV: These imports are here to avoid _ast.ast_patching import in the top level
    # because they are slow and affect serverless startup time
    from ddtrace.appsec._iast._ast.ast_patching import _should_iast_patch
    from ddtrace.appsec._iast._loader import _exec_iast_patched_module

    global _iast_propagation_enabled
    if not _iast_propagation_enabled:
        return
    try:
        ModuleWatchdog.remove_pre_exec_module_hook(_should_iast_patch, _exec_iast_patched_module)
    except KeyError:
        log.warning("IAST is already disabled and it's not in the ModuleWatchdog")
    _iast_propagation_enabled = False


__all__ = [
    "ddtrace_iast_flask_patch",
    "enable_iast_propagation",
    "disable_iast_propagation",
]


def load_iast() -> None:
    """Lazily load the iast module listeners."""
    global _IAST_TO_BE_LOADED
    if _IAST_TO_BE_LOADED:
        _register_fork_handler()
        iast_listen()
        _IAST_TO_BE_LOADED = False
