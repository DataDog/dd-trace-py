"""
Coverage instrumentation for Python 3.12+ using sys.monitoring API.

This module supports two modes:
1. Line-level coverage: Tracks which specific lines are executed (LINE events)
2. File-level coverage: Tracks which files are executed (PY_START events)

The mode is controlled by the _DD_COVERAGE_FILE_LEVEL environment variable.
"""

from bisect import bisect_left
from bisect import bisect_right
import dis
import sys
from types import CodeType
import typing as t

from bytecode import Bytecode

from ddtrace.internal.bytecode_injection import HookType
from ddtrace.internal.compat import is_at_least_py
from ddtrace.internal.coverage.coverage_lines import CoverageLines
from ddtrace.internal.coverage.import_instrumentation_py3_12 import ImportName
from ddtrace.internal.coverage.import_instrumentation_py3_12 import ImportNamesByLine
from ddtrace.internal.coverage.import_instrumentation_py3_12 import import_names_by_line
from ddtrace.internal.coverage.import_instrumentation_py3_12 import inject_import_hooks
from ddtrace.internal.coverage.import_instrumentation_py3_12 import iter_import_events
from ddtrace.internal.coverage.util import is_file_level_coverage_enabled
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.obfuscation import is_obfuscated_code


log = get_logger(__name__)

# This is primarily to make mypy happy without having to nest the rest of this module behind a version check
assert sys.version_info >= (3, 12)  # nosec

EXTENDED_ARG = dis.EXTENDED_ARG
NOP = dis.opmap["NOP"]
RESUME = dis.opmap["RESUME"]
CACHE = 0  # CACHE opcode is always 0 across all CPython versions
LOAD_CONST = dis.opmap["LOAD_CONST"]
IMPORT_NAME = dis.opmap["IMPORT_NAME"]
IMPORT_FROM = dis.opmap["IMPORT_FROM"]
JUMP_FORWARD = dis.opmap["JUMP_FORWARD"]
POP_JUMP_IF_FALSE = dis.opmap["POP_JUMP_IF_FALSE"]
POP_JUMP_IF_TRUE = dis.opmap["POP_JUMP_IF_TRUE"]
POP_JUMP_IF_NONE = dis.opmap["POP_JUMP_IF_NONE"]
POP_JUMP_IF_NOT_NONE = dis.opmap["POP_JUMP_IF_NOT_NONE"]
# LOAD_SMALL_INT was added in 3.14, replacing LOAD_CONST for small integer literals.
LOAD_SMALL_INT = dis.opmap.get("LOAD_SMALL_INT")
_BACKWARD_JUMP_OPCODES = frozenset(op for op in dis.hasjrel if "BACKWARD" in dis.opname[op])
_FORWARD_JUMP_OPCODES = frozenset(op for op in dis.hasjrel if op not in _BACKWARD_JUMP_OPCODES)
_ABS_JUMP_OPCODES = frozenset(dis.hasjabs)
_CONDITIONAL_JUMP_OPCODES = frozenset((POP_JUMP_IF_FALSE, POP_JUMP_IF_TRUE, POP_JUMP_IF_NONE, POP_JUMP_IF_NOT_NONE))
_RETURN_OPCODES = frozenset(op for name in ("RETURN_VALUE", "RETURN_CONST") if (op := dis.opmap.get(name)) is not None)
# Hard bound on inner jump-target scans in _find_conditional_guard_regions so even adversarial
# deeply-nested bytecode falls back conservatively instead of stalling module import.
_MAX_BRANCH_ANALYSIS_STEPS = 50_000

# In Python 3.15 (PEP 810 lazy imports), IMPORT_NAME's arg is bit-packed:
# bits 2+ = name index into co_names, bits 0-1 = lazy/eager flags.
# So the index is arg >> 2. On 3.12-3.14, arg is a plain index (shift by 0).
_IMPORT_NAME_ARG_SHIFT: int = 2 if is_at_least_py(3, 15) else 0

# Detect empty modules: the bytecode pattern varies across Python versions.
# Python 3.12-3.13: RESUME + RETURN_CONST
# Python 3.14: RESUME + LOAD_CONST + RETURN_VALUE (RETURN_CONST was removed)
# Python 3.15+: same as 3.14 but RESUME has a CACHE entry (extra 2 bytes)
# Instead of hardcoding, just compile an empty module to get the expected bytes.
EMPTY_MODULE_BYTES = compile("", "<empty>", "exec").co_code

# Check if file-level coverage is requested
_USE_FILE_LEVEL_COVERAGE = is_file_level_coverage_enabled()
_ACCURATE_IMPORTS_REQUESTED = asbool(env.get("_DD_COVERAGE_ACCURATE_IMPORTS", "false"))
_USE_ACCURATE_IMPORTS: bool = not is_at_least_py(3, 15) and _ACCURATE_IMPORTS_REQUESTED
if _ACCURATE_IMPORTS_REQUESTED and not _USE_ACCURATE_IMPORTS:
    log.info(
        "_DD_COVERAGE_ACCURATE_IMPORTS is enabled, but accurate import tracking is not supported on Python %s; "
        "using conservative static import tracking instead",
        sys.version.split()[0],
    )

# TODO(py-315): Accurate import-hook injection (_DD_COVERAGE_ACCURATE_IMPORTS) is unsupported on
# 3.15+ because the `bytecode` library's CALL codegen segfaults on exec under CPython 3.15.0rc1,
# which is what ddtrace.internal.bytecode_injection.INJECTION_ASSEMBLY relies on to splice hook
# calls after import opcodes (see import_instrumentation_py3_12.inject_import_hooks). Re-enabling
# this needs either an upstream `bytecode` fix, or reimplementing injection on sys.monitoring
# INSTRUCTION events. Static import tracking (iter_import_events/import_names_by_line) already
# works on 3.15+ and is used as the fallback.

EVENT = sys.monitoring.events.PY_START if _USE_FILE_LEVEL_COVERAGE else sys.monitoring.events.LINE
# On Python 3.14+, BRANCH_LEFT fires only on fallthrough and BRANCH_RIGHT only on taken jumps,
# so untaken single-sided guards (like `if TYPE_CHECKING:`) incur zero Python callbacks.
# On Python 3.12/3.13 only the unified BRANCH event exists.
_BRANCH_LEFT_EVENT: t.Optional[int] = getattr(sys.monitoring.events, "BRANCH_LEFT", None)
_BRANCH_RIGHT_EVENT: t.Optional[int] = getattr(sys.monitoring.events, "BRANCH_RIGHT", None)
_HAS_SPLIT_BRANCH_EVENTS: bool = _BRANCH_LEFT_EVENT is not None and _BRANCH_RIGHT_EVENT is not None
_BRANCH_EVENT: int = _BRANCH_LEFT_EVENT if _BRANCH_LEFT_EVENT is not None else sys.monitoring.events.BRANCH

# NOTE: We try tool slots in priority order (4, 3, 1) to avoid colliding with other tools.
# Slot 4 is preferred; slot 1 (COVERAGE_ID) is a last resort since other coverage tools may use it.
# _DD_TOOL_ID is None until register_coverage() succeeds; instrument_all_lines() is a no-op
# while it remains None.
_DD_TOOL_ID: t.Optional[int] = None  # noqa: UP006
_DD_CANDIDATE_SLOTS = (4, 3, 1)

# Store: (hook, path, import_names_by_line, line_hook, file_hook, import_hook)
# IMPORTANT: Do not change t.Dict/t.Tuple to dict/tuple until minimum Python version is 3.11+
# Module-level dict[...]/tuple[...] in Python 3.10 affects import timing. See packages.py for details.
LineHookType = t.Optional[t.Callable[[str, int], None]]  # noqa: UP006
FileHookType = t.Optional[t.Callable[[str], None]]  # noqa: UP006
ImportHookType = t.Optional[t.Callable[[str, ImportName], None]]  # noqa: UP006
CodeHookData = t.Tuple[HookType, str, ImportNamesByLine, LineHookType, FileHookType, ImportHookType]  # noqa: UP006
_CODE_HOOKS: t.Dict[CodeType, CodeHookData] = {}  # noqa: UP006
# Guarded module-level conditional branches:
# {branch_offset: (jump_target, fallthrough_imports, taken_jump_imports)}.
# Populated only for <module> code objects with isolated conditional import regions in file-level mode.
GuardedBranches = t.Dict[  # noqa: UP006
    int, t.Tuple[int, t.Tuple[ImportName, ...], t.Tuple[ImportName, ...]]  # noqa: UP006
]
BranchHookData = t.Tuple[HookType, str, GuardedBranches, ImportHookType]  # noqa: UP006
_BRANCH_HOOKS: t.Dict[CodeType, BranchHookData] = {}  # noqa: UP006

# NOTE: When True (default), _event_handler returns sys.monitoring.DISABLE after recording a
# line so Python stops firing that event for this code location — a performance optimisation that
# avoids redundant callbacks in loops.  CollectInContext.__enter__ then calls restart_events() at
# the start of each test to re-enable them (safe there: it only fires while we believe no other
# tool is registered, so there is nothing else to corrupt).
# Automatically set to False when another sys.monitoring tool (e.g. coverage.py) is detected via
# has_other_monitoring_tools(): without this, our own DISABLE'd lines could only be re-armed via
# the global restart_events(), which would also reset that other tool's disabled-event state,
# corrupting its data.  Without DISABLE, events keep firing on every execution (slightly slower but
# still correct, since CoverageLines.add() is idempotent).
# The flag is re-evaluated in CollectInContext.__enter__ via update_disable_optimization().
# On the True→False transition, _rearm_all_events() re-enables events that were DISABLE'd during
# the window between our install and the other tool registering (e.g. early conftest imports in
# pytest happen before coverage.py registers in pytest_configure).  It does this via a per-code-
# object set_local_events() toggle rather than the global restart_events() — verified empirically
# (see _rearm_all_events()'s docstring) to only affect our own tool's state, leaving any other
# registered tool's disabled-event state untouched.
_use_disable_optimization: bool = True


def has_other_monitoring_tools() -> bool:
    """Check whether any non-datadog tool is registered with sys.monitoring.

    Iterates all six tool slots (0-5) and returns True if any slot other than ours is occupied.
    This is used to decide whether the DISABLE optimisation (and the global restart_events() call
    it requires) is safe to use.

    Note: this can't see the two legacy tool slots that back sys.settrace()/sys.setprofile()-based
    debuggers and profilers. restart_events()'s global reach does include those, but resetting a
    legacy tracer's own DISABLE-equivalent state isn't a correctness issue for it, so this blind
    spot is treated as acceptable.
    """
    for tool_id in range(6):
        if tool_id == _DD_TOOL_ID:
            continue
        if sys.monitoring.get_tool(tool_id):
            return True
    return False


def _branch_events_for_guards(guarded_branches: GuardedBranches) -> int:
    """Return the local sys.monitoring branch event bitmask required for guarded_branches."""
    if not guarded_branches:
        return 0
    if not _HAS_SPLIT_BRANCH_EVENTS:
        return sys.monitoring.events.BRANCH
    assert _BRANCH_LEFT_EVENT is not None and _BRANCH_RIGHT_EVENT is not None  # nosec
    events = 0
    for _, left_imports, right_imports in guarded_branches.values():
        if left_imports:
            events |= _BRANCH_LEFT_EVENT
        if right_imports:
            events |= _BRANCH_RIGHT_EVENT
    return events


def _rearm_all_events() -> None:
    """Re-enable Datadog line events that were DISABLE'd during the early-import window.

    In CPython 3.12+, returning sys.monitoring.DISABLE from a callback replaces specific
    bytecode instructions with their non-instrumented variants. Two APIs can undo that:

    - Calling set_local_events(tool_id, code, event_set) with the SAME event_set it already has
      is a guaranteed no-op: CPython's implementation short-circuits (returns immediately,
      skipping re-instrumentation) whenever the event set passed is identical to what's already
      recorded for that tool+code object. This is deterministic, not a version inconsistency —
      it's just why this function can't simply call set_local_events(_DD_TOOL_ID, code, EVENT).
    - Toggling instead — set_local_events(_DD_TOOL_ID, code, 0) immediately followed by
      set_local_events(_DD_TOOL_ID, code, EVENT) — passes a genuinely different value on the
      first call, which does pass through CPython's real re-instrumentation path and clears our
      own DISABLE marks for that code object. Verified empirically (LINE events, PY_START events,
      and nested code objects) that this toggle only affects the calling tool's own state —
      another tool's DISABLE'd locations are provably left untouched, unlike the global
      sys.monitoring.restart_events() this function used to call.

    We loop over _CODE_HOOKS — the registry of every code object we've instrumented, populated in
    _instrument_with_monitoring() and never cleared — reusing it here for a second purpose:
    finding every code object that might still have a stale DISABLE mark to clear.

    Called on the True→False transition in update_disable_optimization(), i.e. when another
    sys.monitoring tool (e.g. coverage.py) is detected AFTER some events were already DISABLE'd
    during the window between our install and the other tool registering (e.g. early conftest
    imports in pytest happen before coverage.py registers in pytest_configure). Being tool-scoped,
    this no longer depends on careful timing to be safe — it cannot affect any other tool's
    disabled-event state regardless of when it runs.
    """
    # Nothing to re-arm unless we actually own a registered tool slot. set_local_events() requires
    # an integer tool id, so a None _DD_TOOL_ID (no slot ever claimed, or the slot was freed) would
    # otherwise raise "'NoneType' object cannot be interpreted as an integer". In production this
    # only happens when nothing was instrumented (so _CODE_HOOKS is empty and the loop is a no-op
    # anyway); the guard also keeps us safe if our slot was released out from under us.
    if _DD_TOOL_ID is None or sys.monitoring.get_tool(_DD_TOOL_ID) != "datadog":
        return

    for code in _CODE_HOOKS:
        events = EVENT
        if _USE_FILE_LEVEL_COVERAGE and (branch_data := _BRANCH_HOOKS.get(code)) is not None:
            events |= _branch_events_for_guards(branch_data[2])
        sys.monitoring.set_local_events(_DD_TOOL_ID, code, 0)
        sys.monitoring.set_local_events(_DD_TOOL_ID, code, events)


def update_disable_optimization() -> bool:
    """Re-evaluate _use_disable_optimization based on the current sys.monitoring state.

    Called from CollectInContext.__enter__ so that the flag is always in sync with the actual
    set of registered monitoring tools (e.g. coverage.py may have started after our install).

    When another tool is detected for the first time (True→False transition), any events that
    were DISABLE'd during the early-import window (before the other tool registered) are
    re-armed via _rearm_all_events() so per-test contexts don't miss those lines.

    Returns the new value of _use_disable_optimization.
    """
    global _use_disable_optimization
    prev = _use_disable_optimization
    _use_disable_optimization = not has_other_monitoring_tools()
    if prev and not _use_disable_optimization:
        # We were using DISABLE but another tool just appeared.  Re-arm events that were
        # disabled during the window before the other tool registered via _rearm_all_events()
        # (see its docstring for the tool-scoped set_local_events() toggle it uses).
        _rearm_all_events()
    return _use_disable_optimization


def _ensure_registered() -> bool:
    """Claim a tool slot on first call; return True if registered, False if all slots are taken."""
    global _DD_TOOL_ID

    if _DD_TOOL_ID is not None and sys.monitoring.get_tool(_DD_TOOL_ID) == "datadog":
        return True

    for slot in _DD_CANDIDATE_SLOTS:
        try:
            sys.monitoring.use_tool_id(slot, "datadog")
            _DD_TOOL_ID = slot
            break
        except ValueError:
            continue
    else:
        log.warning(
            "No sys.monitoring tool slot available (tried slots %s), not gathering coverage",
            _DD_CANDIDATE_SLOTS,
        )
        return False

    mode = "file-level" if _USE_FILE_LEVEL_COVERAGE else "line-level"
    log.debug("Registered %s coverage tool (tool_id=%d)", mode, _DD_TOOL_ID)
    sys.monitoring.register_callback(_DD_TOOL_ID, EVENT, _event_handler)
    if _USE_FILE_LEVEL_COVERAGE:
        if _HAS_SPLIT_BRANCH_EVENTS:
            assert _BRANCH_LEFT_EVENT is not None and _BRANCH_RIGHT_EVENT is not None  # nosec
            sys.monitoring.register_callback(_DD_TOOL_ID, _BRANCH_LEFT_EVENT, _branch_left_handler)
            sys.monitoring.register_callback(_DD_TOOL_ID, _BRANCH_RIGHT_EVENT, _branch_right_handler)
        else:
            sys.monitoring.register_callback(_DD_TOOL_ID, sys.monitoring.events.BRANCH, _branch_event_handler)
    return True


def instrument_all_lines(code: CodeType, hook: HookType, path: str, package: str) -> tuple[CodeType, CoverageLines]:
    """
    Instrument code for coverage tracking using Python 3.12's monitoring API.

    This function supports two modes based on _DD_COVERAGE_FILE_LEVEL:
    - Line-level: Uses LINE events for detailed line-by-line coverage
    - File-level (default): Uses PY_START events for faster file-level coverage

    Args:
        code: The code object to instrument
        hook: The hook function to call
        path: The file path
        package: The package name

    Returns:
        Tuple of (code object, CoverageLines with instrumentable lines)

    Note: By default callbacks return DISABLE after recording so each line fires only once per
    test context (performance optimisation).  When _use_disable_optimization is False the callback
    returns None instead, trading some performance for compatibility with other sys.monitoring tools.
    """
    if not _ensure_registered():
        return code, CoverageLines()

    return _instrument_with_monitoring(code, hook, path, package)


def _event_handler(code: CodeType, line: int) -> t.Optional[t.Literal[sys.monitoring.DISABLE]]:
    """
    Callback for LINE/PY_START events.

    When _use_disable_optimization is True (default), returns sys.monitoring.DISABLE after
    recording so Python stops firing events for this code location — a performance win for
    loops and hot paths.  CollectInContext then calls restart_events() between tests to
    re-enable them.

    When _use_disable_optimization is False (set when another sys.monitoring tool such as
    coverage.py is active), returns None so events keep firing.  This is slightly slower but
    means restart_events() is never needed, leaving the other tool's state untouched.
    """
    hook_data = _CODE_HOOKS.get(code)
    if hook_data is None:
        return sys.monitoring.DISABLE

    hook, path, import_names, line_hook, file_hook, import_hook = hook_data

    if _USE_FILE_LEVEL_COVERAGE:
        # Report file-level coverage using a dedicated hook. File-level coverage only means "this file executed";
        # import metadata is emitted separately below.
        if file_hook is not None:
            file_hook(path)
        else:
            hook((0, path, None))

        # Conservative static import metadata path. This is the default when accurate import-hook injection is off, and
        # also the fallback if injection fails. It is less precise because PY_START fires before guarded imports are
        # known to execute.
        for import_name in import_names.values():
            if import_hook is not None:
                import_hook(path, import_name)
            else:
                hook((0, path, import_name))
    else:
        if line_hook is not None:
            line_hook(path, line)
            if import_name := import_names.get(line, None):
                if import_hook is not None:
                    import_hook(path, import_name)
                else:
                    hook((line, path, import_name))
        else:
            import_name = import_names.get(line, None)
            hook((line, path, import_name))

    if _use_disable_optimization:
        return sys.monitoring.DISABLE
    return None


def _emit_guarded_imports(
    hook: HookType,
    path: str,
    import_hook: ImportHookType,
    import_names: tuple[ImportName, ...],
) -> None:
    for import_name in import_names:
        if import_hook is not None:
            import_hook(path, import_name)
        else:
            hook((0, path, import_name))


def _branch_left_handler(
    code: CodeType, instruction_offset: int, destination_offset: int
) -> t.Optional[t.Literal[sys.monitoring.DISABLE]]:
    """Callback for BRANCH_LEFT (Python 3.14+): fires when a conditional jump falls through."""
    branch_data = _BRANCH_HOOKS.get(code)
    if branch_data is None:
        return sys.monitoring.DISABLE

    hook, path, guarded_branches, import_hook = branch_data
    guard = guarded_branches.get(instruction_offset)
    if guard is not None:
        jump_target, left_imports, _ = guard
        if destination_offset != jump_target and left_imports:
            _emit_guarded_imports(hook, path, import_hook, left_imports)

    # Disabling BRANCH_LEFT leaves BRANCH_RIGHT independently armed for the opposite direction.
    if _use_disable_optimization:
        return sys.monitoring.DISABLE
    return None


def _branch_right_handler(
    code: CodeType, instruction_offset: int, destination_offset: int
) -> t.Optional[t.Literal[sys.monitoring.DISABLE]]:
    """Callback for BRANCH_RIGHT (Python 3.14+): fires when a conditional jump is taken."""
    branch_data = _BRANCH_HOOKS.get(code)
    if branch_data is None:
        return sys.monitoring.DISABLE

    hook, path, guarded_branches, import_hook = branch_data
    guard = guarded_branches.get(instruction_offset)
    if guard is not None:
        jump_target, _, right_imports = guard
        if destination_offset == jump_target and right_imports:
            _emit_guarded_imports(hook, path, import_hook, right_imports)

    # Disabling BRANCH_RIGHT leaves BRANCH_LEFT independently armed for the opposite direction.
    if _use_disable_optimization:
        return sys.monitoring.DISABLE
    return None


def _branch_event_handler(
    code: CodeType, instruction_offset: int, destination_offset: int
) -> t.Optional[t.Literal[sys.monitoring.DISABLE]]:
    """Callback for unified BRANCH events (Python 3.12/3.13) on modules with conditional imports.

    Guarded imports are withheld from PY_START and emitted here if and only if execution takes
    the matching edge (fallthrough or taken jump) of the isolated conditional branch.
    """
    branch_data = _BRANCH_HOOKS.get(code)
    if branch_data is None:
        return sys.monitoring.DISABLE

    hook, path, guarded_branches, import_hook = branch_data
    guard = guarded_branches.get(instruction_offset)
    if guard is None:
        # Unrelated branch in the same module; silence it when DISABLE optimization is active.
        if _use_disable_optimization:
            return sys.monitoring.DISABLE
        return None

    jump_target, left_imports, right_imports = guard
    is_right = destination_offset == jump_target
    imports_to_emit = right_imports if is_right else left_imports
    other_imports = left_imports if is_right else right_imports

    if imports_to_emit:
        _emit_guarded_imports(hook, path, import_hook, imports_to_emit)

    # On 3.12/3.13 BRANCH covers both directions, so only disable when alone AND the opposite
    # direction has no guarded imports that a later loop iteration or re-exec could still trigger.
    if _use_disable_optimization and not other_imports:
        return sys.monitoring.DISABLE
    return None


def _instrument_with_monitoring(
    code: CodeType, hook: HookType, path: str, package: str
) -> tuple[CodeType, CoverageLines]:
    """
    Instrument code using either LINE events for detailed line-by-line coverage or PY_START for file-level.
    """
    hook_self = getattr(hook, "__self__", None)
    line_hook = getattr(hook_self, "hook_line", None)
    file_hook = getattr(hook_self, "hook_file", None)
    import_hook = getattr(hook_self, "hook_import", None)
    collect_import_coverage = getattr(hook_self, "_collect_import_coverage", False)

    track_lines = not _USE_FILE_LEVEL_COVERAGE
    accurate_file_imports = _USE_FILE_LEVEL_COVERAGE and _USE_ACCURATE_IMPORTS and collect_import_coverage

    guarded_branches: GuardedBranches = {}
    if accurate_file_imports:
        lines = CoverageLines()
        import_names = {}
    elif track_lines or collect_import_coverage:
        # Keep the default path cheap: use raw co_code scanning for line numbers and conservative import metadata.
        lines, import_names, guarded_branches = _extract_lines_and_imports(
            code, package, track_lines=track_lines, collect_imports=collect_import_coverage
        )
    else:
        lines = CoverageLines()
        import_names = {}

    # Recursively instrument nested code objects first. sys.monitoring events must be enabled on the final code
    # objects, not on the original nested constants that may be replaced below.
    new_consts: t.Optional[list[t.Any]] = None
    for const_index, nested_code in enumerate(code.co_consts):
        if isinstance(nested_code, CodeType) and not is_obfuscated_code(nested_code):
            new_nested_code, nested_lines = instrument_all_lines(nested_code, hook, path, package)
            lines.update(nested_lines)
            if new_nested_code is not nested_code:
                if new_consts is None:
                    new_consts = list(code.co_consts)
                new_consts[const_index] = new_nested_code

    if new_consts is not None:
        code = code.replace(co_consts=tuple(new_consts))

    if _USE_FILE_LEVEL_COVERAGE:
        # In file-level mode, PY_START is too coarse for import dependency tracking: it fires when a code object
        # starts, before guarded imports are known to execute. Inject a tiny hook immediately after actual import
        # opcodes instead, and keep PY_START exclusively for file coverage.
        if accurate_file_imports:
            # Accurate mode needs Bytecode.from_code() for hook insertion points. Parse once after nested code objects
            # have been replaced, then use that same Bytecode object both to find import events and to inject hooks.
            bytecode = Bytecode.from_code(code)
            import_events = iter_import_events(bytecode, package, code)
            import_names = import_names_by_line(import_events)
            if code.co_name == "<module>" and package is not None:
                _add_package_dependency(import_names, 0, package)
            try:
                code = inject_import_hooks(bytecode, hook, path, import_events)
            except Exception:
                log.debug(
                    "Failed to inject import hooks into %r; falling back to static import metadata",
                    code,
                    exc_info=True,
                )
            else:
                # Keep the file-level package dependency sentinel. Import hooks cover actual import opcodes, but the
                # current module's dependency on its containing package is not backed by an import opcode.
                import_names = {0: import_names[0]} if 0 in import_names else {}

        # Enable local PY_START events (plus branch events only for <module> code objects with
        # bytecode-verified conditional import regions) for the final code object.
        events = EVENT | _branch_events_for_guards(guarded_branches)
        sys.monitoring.set_local_events(_DD_TOOL_ID, code, events)  # noqa
        _CODE_HOOKS[code] = (hook, path, import_names, line_hook, file_hook, import_hook)
        if guarded_branches:
            _BRANCH_HOOKS[code] = (hook, path, guarded_branches, import_hook)
        else:
            _BRANCH_HOOKS.pop(code, None)

        # Return CoverageLines with line 0 as sentinel to indicate file-level coverage.
        lines = CoverageLines()
        lines.add(0)
        return code, lines

    # Special case for empty modules (eg: __init__.py ):
    # Make sure line 0 is marked as executable, and add package dependency
    if not lines and code.co_name == "<module>" and code.co_code == EMPTY_MODULE_BYTES:
        lines.add(0)
        if package is not None:
            import_names[0] = (package, ("",))

    # Enable local LINE events for the final code object.
    sys.monitoring.set_local_events(_DD_TOOL_ID, code, EVENT)  # noqa
    # Register the generic hook plus specialized hooks when the collector provides them. Keeping file-, line-, and
    # import-level operations separate makes the two coverage modes easier to follow and avoids tuple dispatch in the
    # common ModuleCodeCollector path.
    _CODE_HOOKS[code] = (hook, path, import_names, line_hook, file_hook, import_hook)

    return code, lines


def _add_package_dependency(
    import_names: ImportNamesByLine,
    package_dependency_line: int,
    package: str,
) -> None:
    """Record the current module's dependency on its containing package."""
    if package_dependency_line in import_names:
        existing_package, existing_names = import_names[package_dependency_line]
        import_names[package_dependency_line] = (existing_package or package, ("",) + existing_names)
    else:
        import_names[package_dependency_line] = (package, ("",))


def _parse_varint(iterator: t.Iterator[int]) -> int:
    byte = next(iterator)
    value = byte & 63
    while byte & 64:
        value <<= 6
        byte = next(iterator)
        value |= byte & 63
    return value


def _exception_handler_targets(code: CodeType) -> t.Optional[set[int]]:
    """Decode exception-handler jump targets from CPython 3.11+ co_exceptiontable.

    Returns None if the table is truncated/malformed so callers stay conservative.
    """
    table = code.co_exceptiontable
    if not table:
        return set()

    targets: set[int] = set()
    iterator = iter(table)
    while True:
        try:
            _parse_varint(iterator)  # start
        except StopIteration:
            return targets
        try:
            _parse_varint(iterator)  # length
            targets.add(_parse_varint(iterator) * 2)  # target byte offset
            _parse_varint(iterator)  # depth/lasti
        except StopIteration:
            return None


# (start_inclusive, end_exclusive, branch_offset, is_right_edge, jump_target)
_GuardRegion = t.Tuple[int, int, int, bool, int]  # noqa: UP006


def _decode_module_control_flow(
    code: CodeType,
) -> tuple[list[tuple[int, int, t.Optional[int]]], list[int]]:
    """Decode instruction offsets, opcodes, jump targets, and IMPORT_NAME offsets directly from co_code.

    Avoids dis.get_instructions() so constant formatting (for example repr() of large integers
    under sys.int_max_str_digits) never runs and cannot fail valid module imports.
    """
    co_code = code.co_code
    code_len = len(co_code)
    instructions: list[tuple[int, int, t.Optional[int]]] = []
    import_offsets: list[int] = []

    ext = 0
    i = 0
    while i + 1 < code_len:
        op = co_code[i]
        arg = co_code[i + 1]
        if op == CACHE:
            i += 2
            continue
        if op == EXTENDED_ARG:
            ext = (ext | arg) << 8
            i += 2
            continue

        full_arg = ext | arg
        ext = 0
        nxt = i + 2
        while nxt + 1 < code_len and co_code[nxt] == CACHE:
            nxt += 2

        target: t.Optional[int] = None
        if op in _FORWARD_JUMP_OPCODES:
            target = nxt + full_arg * 2
        elif op in _BACKWARD_JUMP_OPCODES:
            target = nxt - full_arg * 2
        elif op in _ABS_JUMP_OPCODES:
            target = full_arg * 2
        elif op == IMPORT_NAME:
            import_offsets.append(i)

        instructions.append((i, op, target))
        i = nxt

    return instructions, import_offsets


def _has_offset_in_range(sorted_offsets: list[int], lo: int, hi: int) -> bool:
    idx = bisect_left(sorted_offsets, lo)
    return idx < len(sorted_offsets) and sorted_offsets[idx] < hi


def _find_conditional_guard_regions(code: CodeType) -> tuple[_GuardRegion, ...]:
    """Identify isolated module-level conditional branch regions directly from executing bytecode.

    Returns ``(start, end, branch_offset, is_right_edge, jump_target)`` tuples sorted by ``start``
    for forward conditional jumps (``POP_JUMP_IF_FALSE``, ``POP_JUMP_IF_TRUE``,
    ``POP_JUMP_IF_NONE``, ``POP_JUMP_IF_NOT_NONE``):

    - Fallthrough regions ``(branch_offset + 1, jump_target)`` with no incoming external jump or
      exception-handler target.
    - Taken-jump (``else``) regions ``[jump_target, else_end)`` when the preceding instruction
      cannot fall through (``JUMP_FORWARD`` or ``RETURN_*``) and ``branch_offset -> jump_target``
      is the only external entry into the region.

    Only the executing code object is inspected; no source file is read and constants are never
    formatted. Only branches whose body contains at least one ``IMPORT_NAME`` are verified, and
    incoming jumps are indexed by destination for bounded startup work.
    """
    exc_targets = _exception_handler_targets(code)
    if exc_targets is None:
        return ()

    instructions, import_offsets = _decode_module_control_flow(code)
    if not import_offsets:
        return ()

    sorted_exc = sorted(exc_targets)
    offset_to_index: dict[int, int] = {}
    sources_by_dst: dict[int, list[int]] = {}
    for idx, (offset, _op, target) in enumerate(instructions):
        offset_to_index[offset] = idx
        if target is not None:
            sources_by_dst.setdefault(target, []).append(offset)

    unique_dsts = sorted(sources_by_dst)
    # sources_by_dst[d] is appended in ascending instruction offset order, so [0] is min and [-1] is max.
    dst_min_src = [sources_by_dst[d][0] for d in unique_dsts]
    dst_max_src = [sources_by_dst[d][-1] for d in unique_dsts]

    regions: list[_GuardRegion] = []
    code_len = len(code.co_code)
    steps = 0

    for branch_offset, op, jump_target in instructions:
        if op not in _CONDITIONAL_JUMP_OPCODES:
            continue
        if jump_target is None or jump_target <= branch_offset:
            continue

        # 1. Fallthrough (positive) region: (branch_offset, jump_target).
        # Skip branches containing no imports before doing any isolation scan.
        if _has_offset_in_range(import_offsets, branch_offset + 1, jump_target):
            if not _has_offset_in_range(sorted_exc, branch_offset, jump_target):
                lo_idx = bisect_right(unique_dsts, branch_offset)
                hi_idx = bisect_left(unique_dsts, jump_target)
                steps += hi_idx - lo_idx
                if steps > _MAX_BRANCH_ANALYSIS_STEPS:
                    return ()
                has_external_left_jump = False
                for k in range(lo_idx, hi_idx):
                    if dst_min_src[k] <= branch_offset or dst_max_src[k] >= jump_target:
                        has_external_left_jump = True
                        break
                if not has_external_left_jump:
                    regions.append((branch_offset + 1, jump_target, branch_offset, False, jump_target))

        # 2. Taken-jump (else) region: [jump_target, else_end).
        # Valid only when the instruction immediately before jump_target cannot fall through into
        # jump_target and branch_offset -> jump_target is the sole external entry.
        target_idx = offset_to_index.get(jump_target)
        if target_idx is None or target_idx == 0:
            continue
        prev_idx = target_idx - 1
        while prev_idx >= 0 and instructions[prev_idx][1] == NOP:
            prev_idx -= 1
        if prev_idx < 0:
            continue

        _, prev_op, prev_target = instructions[prev_idx]
        else_end: t.Optional[int] = None
        if prev_op == JUMP_FORWARD and prev_target is not None and prev_target > jump_target:
            else_end = prev_target
        elif prev_op in _RETURN_OPCODES:
            # End-of-module else: stop before any cold exception handler or earlier external jump target.
            exc_idx = bisect_left(sorted_exc, jump_target)
            else_end = sorted_exc[exc_idx] if exc_idx < len(sorted_exc) else code_len
            k = bisect_right(unique_dsts, jump_target)
            while k < len(unique_dsts) and unique_dsts[k] < else_end:
                steps += 1
                if steps > _MAX_BRANCH_ANALYSIS_STEPS:
                    return ()
                if dst_min_src[k] < jump_target:
                    else_end = unique_dsts[k]
                    break
                k += 1

        if (
            else_end is not None
            and else_end > jump_target
            and _has_offset_in_range(import_offsets, jump_target, else_end)
            and not _has_offset_in_range(sorted_exc, jump_target, else_end)
        ):
            # At jump_target itself, only branch_offset -> jump_target may enter from outside.
            target_sources = sources_by_dst.get(jump_target, ())
            steps += len(target_sources)
            if steps > _MAX_BRANCH_ANALYSIS_STEPS:
                return ()
            has_other_external_jump = any(
                (j_off < jump_target or j_off >= else_end) and j_off != branch_offset for j_off in target_sources
            )
            if not has_other_external_jump:
                lo_idx = bisect_right(unique_dsts, jump_target)
                hi_idx = bisect_left(unique_dsts, else_end)
                steps += hi_idx - lo_idx
                if steps > _MAX_BRANCH_ANALYSIS_STEPS:
                    return ()
                for k in range(lo_idx, hi_idx):
                    if dst_min_src[k] < jump_target or dst_max_src[k] >= else_end:
                        has_other_external_jump = True
                        break
            if not has_other_external_jump:
                regions.append((jump_target, else_end, branch_offset, True, jump_target))

    regions.sort(key=lambda region: region[0])
    return tuple(regions)


def _innermost_guard_for_offset(offset: int, guard_regions: t.Sequence[_GuardRegion]) -> t.Optional[_GuardRegion]:
    best: t.Optional[_GuardRegion] = None
    best_span = 0
    for region in guard_regions:
        start, end = region[0], region[1]
        if start <= offset < end:
            span = end - start
            if best is None or span < best_span or (span == best_span and start > best[0]):
                best = region
                best_span = span
    return best


def _record_import_entry(
    target_map: ImportNamesByLine,
    key: int,
    import_package: str,
    import_item: str,
) -> None:
    if key in target_map:
        previous_package, previous_names = target_map[key]
        target_map[key] = (
            import_package or previous_package,
            previous_names + (import_item,),
        )
    else:
        target_map[key] = (import_package, (import_item,))


def _extract_lines_and_imports(
    code: CodeType,
    package: str,
    track_lines: bool = True,
    collect_imports: bool = True,
) -> tuple[CoverageLines, ImportNamesByLine, GuardedBranches]:
    """Extract executable line numbers, conservative import metadata, and guarded conditional imports.

    This intentionally avoids Bytecode.from_code()/dis.get_instructions() in the default path. Accurate import hook
    injection needs richer bytecode objects, but conservative import metadata, line extraction, and module-level
    conditional import branch regions are all decoded directly from CPython wordcode with low overhead.

    This raw scanner handles CPython 3.12+ bytecode details that are easy to lose when editing:
    CACHE entries must not enter the argument history; 3.14+ LOAD_SMALL_INT stores the integer directly instead of
    indexing co_consts; dis.findlinestarts() owns the version-specific line table decoding; and 3.15+ PEP 810
    bit-packs IMPORT_NAME's co_names index behind lazy-import flag bits.
    """
    lines = CoverageLines()
    import_names: ImportNamesByLine = {}
    guarded_branches: GuardedBranches = {}

    current_arg: int = 0
    current_import_name: t.Optional[str] = None
    current_import_package: t.Optional[str] = None
    current_import_offset: int = 0
    current_guard: t.Optional[_GuardRegion] = None

    linestarts = dict(dis.findlinestarts(code))

    # Most code objects, functions in particular, import nothing: without an IMPORT_NAME there is no import
    # metadata (IMPORT_FROM follows an IMPORT_NAME, and only <module> records its package), so their lines come
    # from the line table alone, with the same RESUME and CACHE exclusions as the scan below. Opcodes sit at the
    # even offsets of the wordcode.
    co_code = code.co_code
    opcodes = co_code[::2]
    if not collect_imports or (code.co_name != "<module>" and IMPORT_NAME not in opcodes):
        if track_lines:
            for offset, start_line in linestarts.items():
                if start_line is not None and co_code[offset] != RESUME and co_code[offset] != CACHE:
                    lines.add(start_line)
        return lines, import_names, guarded_branches

    has_conditional_jump = (
        POP_JUMP_IF_FALSE in opcodes
        or POP_JUMP_IF_TRUE in opcodes
        or POP_JUMP_IF_NONE in opcodes
        or POP_JUMP_IF_NOT_NONE in opcodes
    )
    guard_regions: tuple[_GuardRegion, ...] = (
        _find_conditional_guard_regions(code)
        if not track_lines and code.co_name == "<module>" and IMPORT_NAME in opcodes and has_conditional_jump
        else ()
    )
    # Sweep-line state over start-sorted guard_regions as IMPORT_NAME offsets advance monotonically.
    next_region_idx = 0
    active_regions: list[_GuardRegion] = []
    # Keyed by (branch_offset, is_right_edge) -> (jump_target, {import_offset: ImportName})
    guarded_imports_by_edge: dict[tuple[int, bool], tuple[int, ImportNamesByLine]] = {}

    line: t.Optional[int] = None
    package_dependency_recorded = False

    # Track the decoded values of the previous two real instructions for import depth.
    # The import sequence is: LOAD_CONST/LOAD_SMALL_INT <level>, LOAD_CONST <fromlist>, IMPORT_NAME.
    # At IMPORT_NAME, prev_prev_value holds the decoded import depth.
    prev_prev_value: t.Any = 0
    prev_value: t.Any = 0

    ext: list[int] = []
    code_iter = iter(enumerate(code.co_code))
    try:
        while True:
            offset, opcode = next(code_iter)
            _, arg = next(code_iter)

            # Skip RESUME and CACHE entries (CACHE=0 on all CPython versions). CACHE entries must not pollute the
            # argument history used for import depth tracking.
            if opcode == RESUME or opcode == CACHE:
                continue

            if offset in linestarts:
                line = linestarts[offset]
                if line is not None:
                    if (
                        collect_imports
                        and code.co_name == "<module>"
                        and not package_dependency_recorded
                        and package is not None
                    ):
                        _add_package_dependency(import_names, 0 if _USE_FILE_LEVEL_COVERAGE else line, package)
                        package_dependency_recorded = True

                    if track_lines:
                        lines.add(line)

            if not collect_imports:
                continue

            if opcode == EXTENDED_ARG:
                ext.append(arg)
                continue

            current_arg = int.from_bytes([*ext, arg], "big", signed=False)
            ext.clear()

            if opcode == IMPORT_NAME and line is not None:
                import_depth = prev_prev_value if isinstance(prev_prev_value, int) else 0
                current_import_name = code.co_names[current_arg >> _IMPORT_NAME_ARG_SHIFT]
                current_import_package = (
                    ".".join(package.split(".")[: -import_depth + 1]) if import_depth > 1 else package
                )
                current_import_offset = offset
                if guard_regions:
                    while next_region_idx < len(guard_regions) and guard_regions[next_region_idx][0] <= offset:
                        region = guard_regions[next_region_idx]
                        if region[1] > offset:
                            active_regions.append(region)
                        next_region_idx += 1
                    if active_regions:
                        active_regions = [region for region in active_regions if region[1] > offset]
                    current_guard = _innermost_guard_for_offset(offset, active_regions) if active_regions else None
                else:
                    current_guard = None

                if current_guard is not None:
                    _, _, branch_offset, is_right_edge, jump_target = current_guard
                    edge_key = (branch_offset, is_right_edge)
                    if edge_key not in guarded_imports_by_edge:
                        guarded_imports_by_edge[edge_key] = (jump_target, {})
                    _record_import_entry(
                        guarded_imports_by_edge[edge_key][1],
                        current_import_offset,
                        current_import_package,
                        current_import_name,
                    )
                else:
                    _record_import_entry(import_names, line, current_import_package, current_import_name)

            # Also track import-from statements since the imported attribute can itself be a module, eg:
            # from my_package import my_module
            if opcode == IMPORT_FROM and line is not None and current_import_name is not None:
                import_from_name = f"{current_import_name}.{code.co_names[current_arg]}"
                if current_guard is not None and current_guard[0] <= offset < current_guard[1]:
                    _, _, branch_offset, is_right_edge, jump_target = current_guard
                    edge_key = (branch_offset, is_right_edge)
                    if edge_key not in guarded_imports_by_edge:
                        guarded_imports_by_edge[edge_key] = (jump_target, {})
                    _record_import_entry(
                        guarded_imports_by_edge[edge_key][1],
                        current_import_offset,
                        current_import_package or package,
                        import_from_name,
                    )
                else:
                    _record_import_entry(import_names, line, current_import_package or package, import_from_name)

            # Decode argument value and shift history after opcode handling. IMPORT_NAME reads
            # prev_prev_value before this block because the import sequence is level, fromlist, IMPORT_NAME.
            if opcode == LOAD_CONST:
                decoded = code.co_consts[current_arg]
            elif LOAD_SMALL_INT is not None and opcode == LOAD_SMALL_INT:
                decoded = current_arg
            else:
                decoded = current_arg
            prev_prev_value = prev_value
            prev_value = decoded

    except StopIteration:
        pass

    if guarded_imports_by_edge:
        grouped: dict[int, tuple[int, tuple[ImportName, ...], tuple[ImportName, ...]]] = {}
        for (branch_offset, is_right_edge), (jump_target, edge_imports) in guarded_imports_by_edge.items():
            imports_tuple = tuple(edge_imports.values())
            prev = grouped.get(branch_offset)
            if prev is None:
                grouped[branch_offset] = (
                    jump_target,
                    () if is_right_edge else imports_tuple,
                    imports_tuple if is_right_edge else (),
                )
            elif is_right_edge:
                grouped[branch_offset] = (prev[0], prev[1], imports_tuple)
            else:
                grouped[branch_offset] = (prev[0], imports_tuple, prev[2])
        guarded_branches.update(grouped)

    return lines, import_names, guarded_branches
