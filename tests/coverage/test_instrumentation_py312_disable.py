"""
Unit test for Python 3.12+ instrumentation DISABLE optimization.

Verifies that _line_event_handler returns sys.monitoring.DISABLE to prevent
repeated callbacks for the same line within a context.
"""

import sys

import pytest


# Tests for the "Datadog is the only monitoring tool" branch run in-process
# and skip when a session-level tool such as pytest-cov already owns another slot. The
# neighboring tests explicitly register another tool to cover the opposite branch.


@pytest.fixture(autouse=True)
def _restore_coverage_tool_state():
    """Snapshot and restore the coverage module's shared sys.monitoring state around each test."""
    if sys.version_info < (3, 12):
        yield
        return

    import ddtrace.internal.coverage.instrumentation_py3_12 as m

    def _datadog_slot():
        return next((s for s in range(6) if sys.monitoring.get_tool(s) == "datadog"), None)

    orig_tool_id = m._DD_TOOL_ID
    orig_use_disable = m._use_disable_optimization
    orig_hooks = dict(m._CODE_HOOKS)
    orig_branch_hooks = dict(m._BRANCH_HOOKS)
    orig_datadog_slot = _datadog_slot()

    try:
        yield
    finally:
        # Restore module globals. _CODE_HOOKS and _BRANCH_HOOKS are restored in place because
        # the live plugin holds references to these same dict objects.
        m._CODE_HOOKS.clear()
        m._CODE_HOOKS.update(orig_hooks)
        m._BRANCH_HOOKS.clear()
        m._BRANCH_HOOKS.update(orig_branch_hooks)
        m._use_disable_optimization = orig_use_disable
        m._DD_TOOL_ID = orig_tool_id

        # Restore the sys.monitoring "datadog" registration to exactly what it was pre-test.
        current_datadog_slot = _datadog_slot()
        if current_datadog_slot != orig_datadog_slot:
            if current_datadog_slot is not None:
                sys.monitoring.free_tool_id(current_datadog_slot)
            if orig_datadog_slot is not None:
                sys.monitoring.use_tool_id(orig_datadog_slot, "datadog")
                sys.monitoring.register_callback(orig_datadog_slot, m.EVENT, m._event_handler)
                if m._USE_FILE_LEVEL_COVERAGE:
                    if m._HAS_SPLIT_BRANCH_EVENTS:
                        sys.monitoring.register_callback(
                            orig_datadog_slot, m._BRANCH_LEFT_EVENT, m._branch_left_handler
                        )
                        sys.monitoring.register_callback(
                            orig_datadog_slot, m._BRANCH_RIGHT_EVENT, m._branch_right_handler
                        )
                    else:
                        sys.monitoring.register_callback(
                            orig_datadog_slot, sys.monitoring.events.BRANCH, m._branch_event_handler
                        )
                # Re-arm local events on the restored code objects so per-test coverage still fires.
                m._rearm_all_events()


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_event_handler_returns_disable():
    """
    Test that _line_event_handler returns DISABLE after recording a line.

    This is critical for performance - returning DISABLE prevents the monitoring
    system from calling the handler repeatedly for the same line (e.g., in loops).
    """
    import ddtrace.internal.coverage.instrumentation_py3_12 as m
    from ddtrace.internal.coverage.instrumentation_py3_12 import _CODE_HOOKS
    from ddtrace.internal.coverage.instrumentation_py3_12 import _USE_FILE_LEVEL_COVERAGE
    from ddtrace.internal.coverage.instrumentation_py3_12 import _event_handler

    # Create a simple code object and register it
    code_obj = compile("x = 1", "<test>", "exec")

    # Track calls to the hook
    calls = []

    def mock_hook(line_info):
        calls.append(line_info)

    # Register the code object with our hook
    _CODE_HOOKS[code_obj] = (mock_hook, "/test/path.py", {}, None, None, None)

    # Pin the DISABLE optimisation on: this test is specifically about the DISABLE-returning
    # behavior, not about how the flag gets computed. Outside this test, the real coverage
    # collection path (CollectInContext.__enter__) may have already flipped it to False -
    # e.g. when another sys.monitoring tool such as pytest-cov's coverage.py (which defaults
    # to the sys.monitoring "sysmon" core on Python 3.14+) is registered for this session.
    prev_use_disable_optimization = m._use_disable_optimization
    m._use_disable_optimization = True

    try:
        # Call the handler
        result = _event_handler(code_obj, 1)

        # CRITICAL: Must return DISABLE to prevent repeated callbacks
        assert result == sys.monitoring.DISABLE, f"_line_event_handler must return sys.monitoring.DISABLE, got {result}"

        # Verify the hook was called
        assert len(calls) == 1
        expected_line = 0 if _USE_FILE_LEVEL_COVERAGE else 1
        assert calls[0] == (expected_line, "/test/path.py", None)
    finally:
        m._use_disable_optimization = prev_use_disable_optimization
        # Cleanup
        if code_obj in _CODE_HOOKS:
            del _CODE_HOOKS[code_obj]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_event_handler_returns_disable_for_missing_code():
    """Test that handler returns DISABLE even when code object is missing (graceful error handling)."""
    from ddtrace.internal.coverage.instrumentation_py3_12 import _event_handler

    # Create a code object that's NOT registered
    code_obj = compile("y = 2", "<test>", "exec")

    # Call handler with unregistered code object
    result = _event_handler(code_obj, 1)

    # Should still return DISABLE (graceful handling)
    assert result == sys.monitoring.DISABLE, f"Handler should return DISABLE even for missing code, got {result}"


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_event_handler_uses_specialized_file_and_import_hooks():
    import ddtrace.internal.coverage.instrumentation_py3_12 as m

    code_obj = compile("x = 1", "<test_file_hooks>", "exec")
    generic_calls = []
    file_calls = []
    import_calls = []
    import_name = ("tests.coverage", ("included_path",))

    old_file_level = m._USE_FILE_LEVEL_COVERAGE
    old_disable = m._use_disable_optimization
    m._USE_FILE_LEVEL_COVERAGE = True
    m._use_disable_optimization = False
    m._CODE_HOOKS[code_obj] = (
        lambda info: generic_calls.append(info),
        "/test/path.py",
        {10: import_name},
        lambda path, line: None,
        lambda path: file_calls.append(path),
        lambda path, name: import_calls.append((path, name)),
    )

    try:
        assert m._event_handler(code_obj, 0) is None
    finally:
        m._CODE_HOOKS.pop(code_obj, None)
        m._USE_FILE_LEVEL_COVERAGE = old_file_level
        m._use_disable_optimization = old_disable

    assert generic_calls == []
    assert file_calls == ["/test/path.py"]
    assert import_calls == [("/test/path.py", import_name)]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_event_handler_uses_specialized_line_and_import_hooks():
    import ddtrace.internal.coverage.instrumentation_py3_12 as m

    code_obj = compile("x = 1", "<test_line_hooks>", "exec")
    generic_calls = []
    line_calls = []
    file_calls = []
    import_calls = []
    import_name = ("tests.coverage", ("included_path",))

    old_file_level = m._USE_FILE_LEVEL_COVERAGE
    old_disable = m._use_disable_optimization
    m._USE_FILE_LEVEL_COVERAGE = False
    m._use_disable_optimization = False
    m._CODE_HOOKS[code_obj] = (
        lambda info: generic_calls.append(info),
        "/test/path.py",
        {7: import_name},
        lambda path, line: line_calls.append((path, line)),
        lambda path: file_calls.append(path),
        lambda path, name: import_calls.append((path, name)),
    )

    try:
        assert m._event_handler(code_obj, 7) is None
    finally:
        m._CODE_HOOKS.pop(code_obj, None)
        m._USE_FILE_LEVEL_COVERAGE = old_file_level
        m._use_disable_optimization = old_disable

    assert generic_calls == []
    assert line_calls == [("/test/path.py", 7)]
    assert file_calls == []
    assert import_calls == [("/test/path.py", import_name)]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_ensure_registered_claims_a_candidate_slot():
    """Test that _ensure_registered() claims a slot from _DD_CANDIDATE_SLOTS (4, 3, 1)."""
    import sys

    import ddtrace.internal.coverage.instrumentation_py3_12 as m

    # Free any slot we previously acquired
    if m._DD_TOOL_ID is not None and sys.monitoring.get_tool(m._DD_TOOL_ID) == "datadog":
        sys.monitoring.free_tool_id(m._DD_TOOL_ID)
    m._DD_TOOL_ID = None

    result = m._ensure_registered()

    try:
        assert result is True, "_ensure_registered() must return True on success"
        assert m._DD_TOOL_ID is not None, "_ensure_registered() must set _DD_TOOL_ID"
        assert m._DD_TOOL_ID in m._DD_CANDIDATE_SLOTS, (
            f"Acquired slot {m._DD_TOOL_ID} is not in candidate slots {m._DD_CANDIDATE_SLOTS}"
        )
        assert sys.monitoring.get_tool(m._DD_TOOL_ID) == "datadog", (
            f"Expected 'datadog' at slot {m._DD_TOOL_ID}, got {sys.monitoring.get_tool(m._DD_TOOL_ID)}"
        )
    finally:
        if m._DD_TOOL_ID is not None and sys.monitoring.get_tool(m._DD_TOOL_ID) == "datadog":
            sys.monitoring.free_tool_id(m._DD_TOOL_ID)
        m._DD_TOOL_ID = None


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_has_other_monitoring_tools_false_when_alone():
    """has_other_monitoring_tools() returns False when only datadog is registered."""
    import sys

    import ddtrace.internal.coverage.instrumentation_py3_12 as m

    # Ensure we have a registered slot
    if m._DD_TOOL_ID is None or sys.monitoring.get_tool(m._DD_TOOL_ID) != "datadog":
        m._DD_TOOL_ID = None
        m._ensure_registered()

    try:
        if m.has_other_monitoring_tools():
            pytest.skip("requires Datadog to be the only active sys.monitoring tool")
        assert m.has_other_monitoring_tools() is False
    finally:
        if m._DD_TOOL_ID is not None and sys.monitoring.get_tool(m._DD_TOOL_ID) == "datadog":
            sys.monitoring.free_tool_id(m._DD_TOOL_ID)
        m._DD_TOOL_ID = None


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_has_other_monitoring_tools_true_when_other_tool_present():
    """has_other_monitoring_tools() returns True when another tool occupies a slot."""
    import sys

    import ddtrace.internal.coverage.instrumentation_py3_12 as m

    # Ensure we have a registered slot
    if m._DD_TOOL_ID is None or sys.monitoring.get_tool(m._DD_TOOL_ID) != "datadog":
        m._DD_TOOL_ID = None
        m._ensure_registered()

    # Pick a slot that is NOT ours
    other_slot = next(s for s in range(6) if s != m._DD_TOOL_ID and not sys.monitoring.get_tool(s))
    sys.monitoring.use_tool_id(other_slot, "other_tool")

    try:
        assert m.has_other_monitoring_tools() is True
    finally:
        sys.monitoring.free_tool_id(other_slot)
        if m._DD_TOOL_ID is not None and sys.monitoring.get_tool(m._DD_TOOL_ID) == "datadog":
            sys.monitoring.free_tool_id(m._DD_TOOL_ID)
        m._DD_TOOL_ID = None


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_update_disable_optimization_disables_when_other_tool_present():
    """update_disable_optimization() sets the flag to False when another tool is active."""
    import sys

    import ddtrace.internal.coverage.instrumentation_py3_12 as m

    # Ensure we have a registered slot
    if m._DD_TOOL_ID is None or sys.monitoring.get_tool(m._DD_TOOL_ID) != "datadog":
        m._DD_TOOL_ID = None
        m._ensure_registered()

    # Pick a free slot and register another tool
    other_slot = next(s for s in range(6) if s != m._DD_TOOL_ID and not sys.monitoring.get_tool(s))
    sys.monitoring.use_tool_id(other_slot, "other_tool")

    try:
        result = m.update_disable_optimization()
        assert result is False, "Should disable optimization when another tool is present"
        assert m._use_disable_optimization is False
    finally:
        sys.monitoring.free_tool_id(other_slot)
        if m._DD_TOOL_ID is not None and sys.monitoring.get_tool(m._DD_TOOL_ID) == "datadog":
            sys.monitoring.free_tool_id(m._DD_TOOL_ID)
        m._DD_TOOL_ID = None
        m._use_disable_optimization = True


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_update_disable_optimization_enables_when_alone():
    """update_disable_optimization() sets the flag to True when only datadog is registered."""
    import sys

    import ddtrace.internal.coverage.instrumentation_py3_12 as m

    # Ensure we have a registered slot
    if m._DD_TOOL_ID is None or sys.monitoring.get_tool(m._DD_TOOL_ID) != "datadog":
        m._DD_TOOL_ID = None
        m._ensure_registered()

    try:
        if m.has_other_monitoring_tools():
            pytest.skip("requires Datadog to be the only active sys.monitoring tool")
        # Force to False first, then verify it gets set back to True
        m._use_disable_optimization = False
        result = m.update_disable_optimization()
        assert result is True, "Should enable optimization when no other tool is present"
        assert m._use_disable_optimization is True
    finally:
        if m._DD_TOOL_ID is not None and sys.monitoring.get_tool(m._DD_TOOL_ID) == "datadog":
            sys.monitoring.free_tool_id(m._DD_TOOL_ID)
        m._DD_TOOL_ID = None
        m._use_disable_optimization = True


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_update_disable_optimization_rearmed_on_transition():
    """On True→False transition, update_disable_optimization() calls _rearm_all_events()
    which re-enables events for our tool via a per-code-object set_local_events() toggle
    (tool-scoped, does not touch any other registered tool's disabled-event state).
    """
    import sys

    import ddtrace.internal.coverage.instrumentation_py3_12 as m
    from ddtrace.internal.coverage.instrumentation_py3_12 import _CODE_HOOKS

    # Ensure we have a registered slot
    if m._DD_TOOL_ID is None or sys.monitoring.get_tool(m._DD_TOOL_ID) != "datadog":
        m._DD_TOOL_ID = None
        m._ensure_registered()

    # Set up a real code object and register it in _CODE_HOOKS
    code_obj = compile("x = 1", "<test_rearm>", "exec")
    calls: list[object] = []
    _CODE_HOOKS[code_obj] = (lambda info: calls.append(info), "/test/rearm.py", {}, None, None, None)
    sys.monitoring.set_local_events(m._DD_TOOL_ID, code_obj, m.EVENT)

    # Start in DISABLE mode (default)
    m._use_disable_optimization = True

    # Simulate: _event_handler returned DISABLE for this code object, silencing events.
    # Confirm events fire, return DISABLE, and then stop firing (event silenced).
    result = m._event_handler(code_obj, 1)
    assert result == sys.monitoring.DISABLE

    # Now another tool registers (simulating coverage.py)
    other_slot = next(s for s in range(6) if s != m._DD_TOOL_ID and not sys.monitoring.get_tool(s))
    sys.monitoring.use_tool_id(other_slot, "other_tool")

    try:
        # Transition: True→False should call _rearm_all_events() internally
        new_val = m.update_disable_optimization()
        assert new_val is False

        # After re-arming, _event_handler should fire again for our code object
        calls.clear()
        result2 = m._event_handler(code_obj, 1)
        assert result2 is None, "After re-arm, handler must return None (not DISABLE)"
        assert len(calls) == 1, "Handler must fire after re-arming"
    finally:
        sys.monitoring.free_tool_id(other_slot)
        if code_obj in _CODE_HOOKS:
            del _CODE_HOOKS[code_obj]
        if m._DD_TOOL_ID is not None and sys.monitoring.get_tool(m._DD_TOOL_ID) == "datadog":
            sys.monitoring.free_tool_id(m._DD_TOOL_ID)
        m._DD_TOOL_ID = None
        m._use_disable_optimization = True


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_update_disable_optimization_does_not_crash_without_registered_tool():
    """A True to False transition must not crash when no tool slot is currently owned."""
    import sys

    import ddtrace.internal.coverage.instrumentation_py3_12 as m
    from ddtrace.internal.coverage.instrumentation_py3_12 import _CODE_HOOKS

    # Force the inconsistent state: no owned tool slot (_DD_TOOL_ID is None) but a populated hook
    # registry. We only null the module global; we deliberately do not touch the real "datadog"
    # tool registration so the surrounding session state is restored exactly afterwards.
    prev_tool_id = m._DD_TOOL_ID
    prev_use_disable_optimization = m._use_disable_optimization
    m._DD_TOOL_ID = None
    m._use_disable_optimization = True

    code_obj = compile("x = 1", "<test_no_tool>", "exec")
    _CODE_HOOKS[code_obj] = (lambda info: None, "/test/no_tool.py", {}, None, None, None)

    # Register another tool in a free slot so update_disable_optimization() takes the True→False
    # transition, which is what triggers _rearm_all_events().
    other_slot = next(s for s in range(6) if not sys.monitoring.get_tool(s))
    sys.monitoring.use_tool_id(other_slot, "other_tool")

    try:
        # Must not raise even though _DD_TOOL_ID is None.
        result = m.update_disable_optimization()
        assert result is False, "Another tool is present, so the optimisation must be disabled"
    finally:
        sys.monitoring.free_tool_id(other_slot)
        _CODE_HOOKS.pop(code_obj, None)
        m._DD_TOOL_ID = prev_tool_id
        m._use_disable_optimization = prev_use_disable_optimization


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_event_handler_returns_none_when_other_tool_present():
    """When another sys.monitoring tool is active, _event_handler returns None instead of DISABLE."""
    import sys

    import ddtrace.internal.coverage.instrumentation_py3_12 as m
    from ddtrace.internal.coverage.instrumentation_py3_12 import _CODE_HOOKS
    from ddtrace.internal.coverage.instrumentation_py3_12 import _event_handler

    # Ensure we have a registered slot
    if m._DD_TOOL_ID is None or sys.monitoring.get_tool(m._DD_TOOL_ID) != "datadog":
        m._DD_TOOL_ID = None
        m._ensure_registered()

    # Register another tool
    other_slot = next(s for s in range(6) if s != m._DD_TOOL_ID and not sys.monitoring.get_tool(s))
    sys.monitoring.use_tool_id(other_slot, "other_tool")

    # Set up a code hook
    code_obj = compile("x = 1", "<test>", "exec")
    calls = []
    _CODE_HOOKS[code_obj] = (lambda info: calls.append(info), "/test/path.py", {}, None, None, None)

    try:
        # Update the flag based on detected tools
        m.update_disable_optimization()

        result = _event_handler(code_obj, 1)
        assert result is None, f"Should return None when another tool is present, got {result}"
        assert len(calls) == 1
    finally:
        sys.monitoring.free_tool_id(other_slot)
        if code_obj in _CODE_HOOKS:
            del _CODE_HOOKS[code_obj]
        if m._DD_TOOL_ID is not None and sys.monitoring.get_tool(m._DD_TOOL_ID) == "datadog":
            sys.monitoring.free_tool_id(m._DD_TOOL_ID)
        m._DD_TOOL_ID = None
        m._use_disable_optimization = True


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.12+ monitoring API only")
def test_rearm_all_events_preserves_branch_events_on_guarded_modules():
    """_rearm_all_events() restores only the required branch events for guarded module code objects."""
    import sys

    import ddtrace.internal.coverage.instrumentation_py3_12 as m

    if not m._USE_FILE_LEVEL_COVERAGE:
        pytest.skip("Branch-guarded conditional import tracking is file-level only")

    if m._DD_TOOL_ID is None or sys.monitoring.get_tool(m._DD_TOOL_ID) != "datadog":
        m._DD_TOOL_ID = None
        m._ensure_registered()

    left_only_code = compile("if flag:\n    import os\n", "<left_only>", "exec")
    both_sides_code = compile("if flag:\n    import os\nelse:\n    import sys\n", "<both_sides>", "exec")
    fn_code = compile("def f():\n    return 1\n", "<plain_fn>", "exec").co_consts[0]
    dummy_import = ("", ("os",))
    m._CODE_HOOKS[left_only_code] = (lambda info: None, "/test/left.py", {}, None, None, None)
    m._BRANCH_HOOKS[left_only_code] = (lambda info: None, "/test/left.py", {0: (2, (dummy_import,), ())}, None)
    m._CODE_HOOKS[both_sides_code] = (lambda info: None, "/test/both.py", {}, None, None, None)
    m._BRANCH_HOOKS[both_sides_code] = (
        lambda info: None,
        "/test/both.py",
        {0: (2, (dummy_import,), (dummy_import,))},
        None,
    )
    m._CODE_HOOKS[fn_code] = (lambda info: None, "/test/plain.py", {}, None, None, None)

    try:
        m._rearm_all_events()
        expected_left = m.EVENT | (m._BRANCH_LEFT_EVENT if m._HAS_SPLIT_BRANCH_EVENTS else sys.monitoring.events.BRANCH)
        expected_both = m.EVENT | (
            (m._BRANCH_LEFT_EVENT | m._BRANCH_RIGHT_EVENT)
            if m._HAS_SPLIT_BRANCH_EVENTS
            else sys.monitoring.events.BRANCH
        )
        assert sys.monitoring.get_local_events(m._DD_TOOL_ID, left_only_code) == expected_left
        assert sys.monitoring.get_local_events(m._DD_TOOL_ID, both_sides_code) == expected_both
        assert sys.monitoring.get_local_events(m._DD_TOOL_ID, fn_code) == m.EVENT
    finally:
        m._CODE_HOOKS.pop(left_only_code, None)
        m._BRANCH_HOOKS.pop(left_only_code, None)
        m._CODE_HOOKS.pop(both_sides_code, None)
        m._BRANCH_HOOKS.pop(both_sides_code, None)
        m._CODE_HOOKS.pop(fn_code, None)
