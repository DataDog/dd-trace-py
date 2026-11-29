"""Tests for the native line collector's payload encoding and test records (CPython 3.12+)."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time

import pytest


if sys.version_info < (3, 12):
    pytest.skip("native line coverage needs sys.monitoring", allow_module_level=True)
pytest.importorskip("ddtrace.internal.coverage._linecov")

_REPO_ROOT = Path(__file__).resolve().parents[3]

_LINUX_ONLY = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the SIGTERM watchdog runs on Linux only")


def _run_isolated(script: str, cwd=None, env=None) -> str:
    # A subprocess: the collector registers a sys.monitoring tool and process-wide state. It leads a
    # process group of its own: when it ends, or 120 s after it started, every process left in the
    # group is killed, so nothing a test starts outlives the test.
    with (
        tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as out,
        tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as err,
    ):
        process = subprocess.Popen(
            [sys.executable, "-c", textwrap.dedent(script)],
            env={**os.environ, "_DD_COVERAGE_NATIVE_LINES": "true", **(env or {})},
            cwd=cwd,
            stdout=out,
            stderr=err,
            start_new_session=True,
        )
        deadline = time.monotonic() + 120
        ended = False
        try:
            # Not reaped until the group is killed: the group keeps its number while its leader exists.
            while not ended and time.monotonic() < deadline:
                ended = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
                if not ended:
                    time.sleep(0.02)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(), err.read()
    assert ended, "still running 120 s after it started\n" + stdout + stderr
    assert process.returncode == 0, stdout + stderr
    return stdout


# Defines wait_until_blocked(pid) in a test script, through exec(), outside any file coverage records.
_WAIT_UNTIL_BLOCKED = textwrap.dedent(
    """\
    def wait_until_blocked(pid):
        # Returns once the main thread of pid has slept for 30 ms without being woken: a process that
        # says it is ready just before a call that blocks for good is then in the call. A thread
        # waiting for the GIL wakes every 5 ms, so it does not pass. Returns at once when pid has
        # ended. Without /proc, waits 0.2 s instead.
        import os
        import time

        if not os.path.isdir("/proc/self/task"):
            time.sleep(0.2)
            return
        path = "/proc/%d/task/%d/status" % (pid, pid)
        deadline = time.monotonic() + 30
        last = since = None
        while time.monotonic() < deadline:
            try:
                with open(path) as f:
                    fields = dict(line.split(":", 1) for line in f if ":" in line)
            except FileNotFoundError:
                return
            state = fields["State"].split()[0]
            if state in ("Z", "X"):
                return
            seen = (state, fields["voluntary_ctxt_switches"].strip(), fields["nonvoluntary_ctxt_switches"].strip())
            now = time.monotonic()
            if state != "S" or seen != last:
                last, since = seen, now
            elif now - since >= 0.03:
                return
            time.sleep(0.005)
        raise AssertionError("%d not blocked 30 s after it was ready" % pid)
    """
)


_RECORDING_SCRIPT = f"""
    import json
    import sys
    from unittest.mock import patch

    sys.path.insert(0, {str(_REPO_ROOT)!r})

    import pytest

    from ddtrace.testing.internal.pytest.plugin import TestOptPlugin
    from ddtrace.testing.internal.tracer_api.coverage import CoverageData
    from ddtrace.testing.internal.tracer_api.coverage import native_record_bitmaps
    from tests.testing.mocks import mock_api_client_settings
    from tests.testing.mocks import setup_standard_mocks

    records = []

    def put_test_coverage(self, test_run, coverage_data):
        # Natively, the plugin hands over each test's or execution's window as its record.
        workspace = self.manager.workspace_path
        if isinstance(coverage_data, CoverageData):
            bitmaps = coverage_data.get_coverage_bitmaps(relative_to=workspace)
        else:
            bitmaps = native_record_bitmaps(coverage_data, workspace)
        files = {{}}
        for path, bitmap in bitmaps:
            files[path] = sorted(
                i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)
            )
        records.append({{"span_id": test_run.span_id, "files": files}})

    with (
        patch(
            "ddtrace.testing.internal.session_manager.APIClient",
            return_value=mock_api_client_settings(auto_retries_enabled=True, coverage_enabled=True),
        ),
        setup_standard_mocks(),
        patch.object(TestOptPlugin, "_put_test_coverage", put_test_coverage),
    ):
        pytest.main(["--ddtrace", "-p", "no:cacheprovider", "-p", "no:randomly", "-q", "%s"])
    print(json.dumps(records))
"""


def test_hooks_around_the_executions_count_for_the_test(tmp_path) -> None:
    """The repo's hooks that run around a test's executions, outside each execution's window, run
    for the test: their lines are in its record. pytest calls the logreport hooks after an execution,
    and the logstart and logfinish hooks and protocol wrappers around all of them.
    """
    (tmp_path / "hooks_helper.py").write_text(
        "def on_logstart():\n"
        "    started = True\n"
        "    return started\n"
        "\n"
        "\n"
        "def on_logreport():\n"
        "    reported = True\n"
        "    return reported\n"
        "\n"
        "\n"
        "def on_logfinish():\n"
        "    finished = True\n"
        "    return finished\n"
        "\n"
        "\n"
        "def around_protocol():\n"
        "    wrapped = True\n"
        "    return wrapped\n"
    )
    (tmp_path / "conftest.py").write_text(
        "import pytest\n"
        "\n"
        "import hooks_helper\n"
        "\n"
        "\n"
        "def pytest_runtest_logstart(nodeid, location):\n"
        "    hooks_helper.on_logstart()\n"
        "\n"
        "\n"
        "def pytest_runtest_logreport(report):\n"
        "    hooks_helper.on_logreport()\n"
        "\n"
        "\n"
        "def pytest_runtest_logfinish(nodeid, location):\n"
        "    hooks_helper.on_logfinish()\n"
        "\n"
        "\n"
        "@pytest.hookimpl(hookwrapper=True)\n"
        "def pytest_runtest_protocol(item, nextitem):\n"
        "    hooks_helper.around_protocol()\n"
        "    yield\n"
    )
    (tmp_path / "test_one.py").write_text("def test_one():\n    assert True\n")
    output = _run_isolated(
        _RECORDING_SCRIPT % "test_one.py",
        cwd=tmp_path,
        env={"DD_API_KEY": "test-key", "DD_CIVISIBILITY_FLAKY_RETRY_ENABLED": "false"},
    )
    records = json.loads(output.strip().splitlines()[-1])
    assert len(records) == 1 and records[0]["span_id"] is not None, records
    files = records[0]["files"]
    helper = next(v for k, v in files.items() if k.endswith("hooks_helper.py"))
    conftest = next(v for k, v in files.items() if k.endswith("conftest.py"))
    assert {2, 3, 7, 8, 12, 13, 17, 18} <= set(helper), files
    assert {7, 11, 15, 20, 21} <= set(conftest), files


def test_each_execution_gets_its_own_record(tmp_path) -> None:
    """A retried test sends one coverage record per execution, each with the lines that execution
    ran: here the first run fails on one branch and its automatic retry passes on the other.
    """
    (tmp_path / "test_flaky.py").write_text(
        "from pathlib import Path\n"
        "\n"
        'MARKER = Path(__file__).with_name("ran_once")\n'
        "\n"
        "\n"
        "def test_flaky():\n"
        "    if not MARKER.exists():\n"
        '        MARKER.write_text("")\n'
        "        first = 1\n"
        "        assert first == 2\n"
        "    second = 2\n"
        "    assert second == 2\n"
    )
    output = _run_isolated(
        _RECORDING_SCRIPT % "test_flaky.py",
        cwd=tmp_path,
        env={
            "DD_API_KEY": "test-key",
            "DD_CIVISIBILITY_FLAKY_RETRY_ENABLED": "true",
            "DD_CIVISIBILITY_FLAKY_RETRY_COUNT": "5",
            "DD_CIVISIBILITY_DYNAMIC_ATR_ENABLED": "false",
            "_DD_CIVISIBILITY_OUT_OF_SESSION_RETRIES_ENABLED": "0",
        },
    )
    records = json.loads(output.strip().splitlines()[-1])
    span_ids = {record["span_id"] for record in records}
    assert None not in span_ids and len(span_ids) == len(records) == 2, records
    lines = [next(v for k, v in record["files"].items() if k.endswith("test_flaky.py")) for record in records]
    # Lines 1, 3 and 6 are the file's initialisers, which every test that runs the file's code gets.
    assert lines == [[1, 3, 6, 7, 8, 9, 10], [1, 3, 6, 7, 11, 12]], records


def test_new_parameter_of_a_suite_fixture_replaces_the_previous_setup(tmp_path) -> None:
    """A test that sets up a module-scoped fixture for a new parameter gets that setup's lines and not
    the previous parameter's, which was still cached when the test's setup started.
    """
    (tmp_path / "fixture_helper.py").write_text(
        textwrap.dedent(
            """\
            def set_up_a():
                a = 1
                return a


            def set_up_b():
                b = 2
                return b
            """
        )
    )
    (tmp_path / "test_param.py").write_text(
        "import pytest\n"
        "\n"
        "import fixture_helper\n"
        "\n"
        "\n"
        '@pytest.fixture(scope="module", params=["a", "b"])\n'
        "def resource(request):\n"
        '    if request.param == "a":\n'
        "        return fixture_helper.set_up_a()\n"
        "    return fixture_helper.set_up_b()\n"
        "\n"
        "\n"
        "def test_uses(resource):\n"
        "    assert resource\n"
    )
    output = _run_isolated(
        _RECORDING_SCRIPT % "test_param.py",
        cwd=tmp_path,
        env={"DD_API_KEY": "test-key", "DD_CIVISIBILITY_FLAKY_RETRY_ENABLED": "false"},
    )
    records = json.loads(output.strip().splitlines()[-1])
    assert len(records) == 2, records
    lines = [next(v for k, v in record["files"].items() if k.endswith("fixture_helper.py")) for record in records]
    # Lines 1 and 6 are the file's initialisers.
    assert lines == [[1, 2, 3, 6], [1, 6, 7, 8]], records


def test_a_test_skipped_before_it_starts_gets_no_suite_fixture(tmp_path) -> None:
    """A test a skip mark skips before its setup runs no code, so it gets no suite fixture's lines,
    even one that is set up already. A test that a fixture skips during its setup has started: it
    gets the suite fixtures its setup used.
    """
    (tmp_path / "fixture_helper.py").write_text("def set_up():\n    value = 1\n    return value\n")
    (tmp_path / "test_skips.py").write_text(
        "import pytest\n"
        "\n"
        "import fixture_helper\n"
        "\n"
        "\n"
        '@pytest.fixture(scope="module")\n'
        "def resource():\n"
        "    return fixture_helper.set_up()\n"
        "\n"
        "\n"
        "@pytest.fixture\n"
        "def stop():\n"
        '    pytest.skip("stops in setup")\n'
        "\n"
        "\n"
        "def test_first(resource):\n"
        "    assert resource\n"
        "\n"
        "\n"
        '@pytest.mark.skip(reason="skipped before it starts")\n'
        "def test_marked(resource):\n"
        "    assert resource\n"
        "\n"
        "\n"
        "def test_stopped(resource, stop):\n"
        "    assert resource\n"
    )
    output = _run_isolated(
        _RECORDING_SCRIPT % "test_skips.py",
        cwd=tmp_path,
        env={"DD_API_KEY": "test-key", "DD_CIVISIBILITY_FLAKY_RETRY_ENABLED": "false"},
    )
    records = json.loads(output.strip().splitlines()[-1])
    assert len(records) == 3, records
    helper = [
        next((v for k, v in record["files"].items() if k.endswith("fixture_helper.py")), None) for record in records
    ]
    assert helper == [[1, 2, 3], None, [1, 2, 3]], records


def test_wide_fixture_teardowns_run_for_no_test(tmp_path) -> None:
    """Session fixtures and the teardowns of module and session fixtures run for no test, also when
    they run in the last test's teardown. A test that requests a module fixture set up earlier
    through request.getfixturevalue(), outside its fixture closure, gets the fixture's setup lines.
    Once collection ends, FixtureDef has pytest's own __init__ again.
    """
    (tmp_path / "fixture_helper.py").write_text(
        textwrap.dedent(
            """\
            def set_up():
                value = 1
                return value


            def tear_down():
                done = True
                return done


            def set_up_session():
                session_value = 2
                return session_value


            def tear_down_session():
                session_done = True
                return session_done
            """
        )
    )
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """\
            import pytest

            import fixture_helper


            @pytest.fixture(scope="session")
            def session_resource():
                yield fixture_helper.set_up_session()
                fixture_helper.tear_down_session()
            """
        )
    )
    (tmp_path / "test_teardown.py").write_text(
        textwrap.dedent(
            """\
            from _pytest.fixtures import FixtureDef
            import pytest

            import fixture_helper


            @pytest.fixture(scope="module")
            def resource():
                yield fixture_helper.set_up()
                fixture_helper.tear_down()


            def test_first(resource, session_resource):
                assert resource and session_resource


            def test_dynamic(request):
                assert request.getfixturevalue("resource")
                with open("init.txt", "w") as f:
                    f.write(FixtureDef.__init__.__qualname__)
            """
        )
    )
    output = _run_isolated(
        _RECORDING_SCRIPT % "test_teardown.py",
        cwd=tmp_path,
        env={"DD_API_KEY": "test-key", "DD_CIVISIBILITY_FLAKY_RETRY_ENABLED": "false"},
    )
    assert (tmp_path / "init.txt").read_text() == "FixtureDef.__init__"
    records = json.loads(output.strip().splitlines()[-1])
    assert len(records) == 2, records
    lines = [next(v for k, v in record["files"].items() if k.endswith("fixture_helper.py")) for record in records]
    # Lines 1, 6, 11 and 16 are the file's initialisers.
    assert lines == [[1, 2, 3, 6, 11, 16], [1, 2, 3, 6, 11, 16]], records


def test_fixtures_of_a_session_a_test_runs_count_for_the_test(tmp_path) -> None:
    """A pytest session that a test runs in the same process creates its fixtures after the outer
    collection has ended. Their setups and teardowns run in the test's context, and no fixture is
    left behind for later tests to check.
    """
    (tmp_path / "inner_helper.py").write_text(
        textwrap.dedent(
            """\
            def set_up():
                value = 1
                return value


            def tear_down():
                done = True
                return done
            """
        )
    )
    (tmp_path / "inner").mkdir()
    (tmp_path / "inner" / "test_inner.py").write_text(
        textwrap.dedent(
            """\
            import pytest

            import inner_helper


            @pytest.fixture(scope="module")
            def resource():
                yield inner_helper.set_up()
                inner_helper.tear_down()


            def test_inner(resource):
                assert resource
            """
        )
    )
    (tmp_path / "test_outer.py").write_text(
        textwrap.dedent(
            """\
            import pytest

            from ddtrace.testing.internal.pytest import fixture_coverage


            def test_outer():
                exit_code = pytest.main(["-p", "no:cacheprovider", "-p", "no:randomly", "-q", "inner"])
                with open("outer.txt", "w") as f:
                    f.write("%d %d" % (exit_code, len(fixture_coverage._set_up_with_context)))
            """
        )
    )
    output = _run_isolated(
        _RECORDING_SCRIPT % "test_outer.py",
        cwd=tmp_path,
        env={"DD_API_KEY": "test-key", "DD_CIVISIBILITY_FLAKY_RETRY_ENABLED": "false"},
    )
    assert (tmp_path / "outer.txt").read_text() == "0 0"
    records = json.loads(output.strip().splitlines()[-1])
    assert len(records) == 1, records
    lines = next(v for k, v in records[0]["files"].items() if k.endswith("inner_helper.py"))
    # Lines 1 and 6 are the file's initialisers.
    assert lines == [1, 2, 3, 6, 7, 8], records


def test_nested_windows_keep_no_lines_armed(tmp_path) -> None:
    """The test's window, its execution's window and a suite fixture's setup window nest on one
    thread. Only the innermost one keeps lines armed, so loops run with their lines disabled after
    the first pass, and each record still has every line.
    """
    (tmp_path / "work.py").write_text(
        textwrap.dedent(
            """\
            def work(n):
                total = 0
                for i in range(n):
                    total += i
                return total
            """
        )
    )
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(
            """\
            import json

            import pytest

            import work


            @pytest.fixture(scope="module")
            def resource():
                return work.work(500)


            def pytest_sessionfinish(session):
                from ddtrace.internal.coverage import _linecov

                with open("stats.json", "w") as f:
                    json.dump(_linecov.stats(), f)
            """
        )
    )
    (tmp_path / "test_nested.py").write_text(
        textwrap.dedent(
            """\
            import work


            def test_first(resource):
                assert work.work(500) == resource


            def test_second(resource):
                assert resource
            """
        )
    )
    output = _run_isolated(
        _RECORDING_SCRIPT % "test_nested.py",
        cwd=tmp_path,
        env={"DD_API_KEY": "test-key", "DD_CIVISIBILITY_FLAKY_RETRY_ENABLED": "false"},
    )
    records = json.loads(output.strip().splitlines()[-1])
    stats = json.loads((tmp_path / "stats.json").read_text())
    assert stats["events_kept"] == 0, stats
    assert len(records) == 2, records
    lines = [next(v for k, v in record["files"].items() if k.endswith("work.py")) for record in records]
    assert lines == [[1, 2, 3, 4, 5], [1, 2, 3, 4, 5]], records


def test_pack_matches_bitmaps(tmp_path) -> None:
    """pack() encodes what bitmaps(True) returns, including the longer msgpack forms: more than 15
    files, paths longer than 31 bytes and bitmaps longer than 255 bytes.
    """
    _run_isolated(
        f"""
        import os
        import sys

        from ddtrace.internal.coverage import native_lines
        from ddtrace.testing.internal.tracer_api import msgpack_packb

        sys.monitoring.use_tool_id(5, "test")
        assert native_lines.init(5)
        root = {str(tmp_path)!r}
        native_lines.set_report_root(root)
        functions = []
        for i in range(20):
            path = os.path.join(root, "a_package_directory_with_a_long_name", f"module_{{i}}.py")
            padding = "Z = 0\\n" * (2100 if i == 0 else 1)
            source = "X = 1\\n" + padding + "def f(x):\\n    y = x + 1\\n    return y\\n"
            code = compile(source, path, "exec")
            native_lines.instrument(code, path)
            namespace = {{}}
            exec(code, namespace)
            functions.append(namespace["f"])
        outside = compile("def g():\\n    return 1\\n", "/elsewhere/module.py", "exec")
        native_lines.instrument(outside, "/elsewhere/module.py")
        namespace = {{}}
        exec(outside, namespace)

        context = native_lines.new_context()
        previous = context.enter()
        for function in functions:
            function(1)
        namespace["g"]()
        context.exit(previous)

        bitmaps = context.bitmaps(True)
        count, packed = context.pack("filename", "bitmap")
        assert count == len(bitmaps) == 20, (count, len(bitmaps))
        assert max(len(bitmap) for _, bitmap in bitmaps) > 255
        assert packed == msgpack_packb([{{"filename": path, "bitmap": bitmap}} for path, bitmap in bitmaps])

        empty = native_lines.new_context()
        assert empty.pack("filename", "bitmap") == (0, msgpack_packb([]))
        """
    )


def test_pack_event_matches_packb(tmp_path) -> None:
    """pack_event() encodes the record's whole coverage event as the writer would: each id in msgpack's
    shortest form, then the files pack() encodes. A record with no files has no event. An id the
    tracer's packer would not pack as an unsigned integer raises OverflowError.
    """
    _run_isolated(
        f"""
        import os
        import sys

        from ddtrace.internal.coverage import native_lines
        from ddtrace.testing.internal.tracer_api import msgpack_packb
        from ddtrace.testing.internal.writer import TestCoverageWriter

        sys.monitoring.use_tool_id(5, "test")
        assert native_lines.init(5)
        root = {str(tmp_path)!r}
        native_lines.set_report_root(root)
        functions = []
        for i in range(17):
            path = os.path.join(root, f"module_{{i}}.py")
            code = compile("X = 1\\ndef f(x):\\n    y = x + 1\\n    return y\\n", path, "exec")
            native_lines.instrument(code, path)
            namespace = {{}}
            exec(code, namespace)
            functions.append(namespace["f"])

        context = native_lines.new_context()
        previous = context.enter()
        for function in functions:
            function(1)
        context.exit(previous)

        file_keys, event_keys = TestCoverageWriter.FILE_KEYS, TestCoverageWriter.EVENT_KEYS
        files = [dict(zip(file_keys, item)) for item in context.bitmaps(True)]
        assert len(files) == 17
        ids = [None, 0, 1, 127, 128, 255, 256, 65535, 65536, 2**32 - 1, 2**32, 2**63, 2**64 - 1]
        for k, session_id in enumerate(ids):
            suite_id, span_id = ids[(k + 1) % len(ids)], ids[(k + 2) % len(ids)]
            event = msgpack_packb(dict(zip(event_keys, (session_id, suite_id, span_id, files))))
            packed = context.pack_event(file_keys, event_keys, session_id, suite_id, span_id)
            assert packed == (17, event), (session_id, suite_id, span_id)

        empty = native_lines.new_context()
        assert empty.pack_event(file_keys, event_keys, 1, 2, 3) == (0, None)

        for bad_id in (-1, 2**64):
            try:
                context.pack_event(file_keys, event_keys, 1, 2, bad_id)
            except OverflowError:
                pass
            else:
                raise AssertionError(bad_id)
        for bad_args in (
            (file_keys, event_keys, 1, 2),
            (event_keys, file_keys, 1, 2, 3),
            (file_keys, event_keys, "1", 2, 3),
            (file_keys, ("a", "b", "c", 4), 1, 2, 3),
        ):
            try:
                context.pack_event(*bad_args)
            except TypeError:
                pass
            else:
                raise AssertionError(bad_args)
        """
    )


@pytest.mark.parametrize("tracer", ["none", "settrace", "coverage"])
def test_lines_under_a_settrace_tracer(tmp_path, tracer) -> None:
    """A tracer set with sys.settrace before the collector starts, such as coverage.py's C tracer that
    pytest-cov starts, makes the INSTRUCTION probe self-test fail: the collector uses LINE events and
    records the same lines as with no other tracer.
    """
    if tracer == "coverage":
        pytest.importorskip("coverage")
    output = _run_isolated(
        f"""
        import json
        import os
        import sys

        tracer = {tracer!r}
        if tracer == "settrace":
            sys.settrace(lambda frame, event, arg: None)
        elif tracer == "coverage":
            import coverage

            cov = coverage.Coverage(data_file=None, config_file=False)
            cov.start()
            assert sys.gettrace() is not None, "coverage.py did not trace through sys.settrace"

        from ddtrace.internal.coverage import _linecov
        from ddtrace.internal.coverage import native_lines

        sys.monitoring.use_tool_id(5, "test")
        assert native_lines.init(5)
        root = {str(tmp_path)!r}
        native_lines.set_report_root(root)
        path = os.path.join(root, "work.py")
        source = "def work(n):\\n    total = 0\\n    for i in range(n):\\n        total += i\\n    return total\\n"
        code = compile(source, path, "exec")
        native_lines.instrument(code, path)
        namespace = {{}}
        exec(code, namespace)
        runs = []
        for _ in range(3):
            context = native_lines.new_context()
            previous = context.enter()
            namespace["work"](3)
            context.exit(previous)
            runs.append(
                {{
                    os.path.basename(name): [
                        i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)
                    ]
                    for name, bitmap in context.bitmaps(True)
                }}
            )
        sys.settrace(None)
        result = {{
            "events": native_lines.self_tests()["events"],
            "probes": _linecov.HAVE_INSTRUCTION_PROBES,
            "runs": runs,
        }}
        print(json.dumps(result))
        """,
        env={"COVERAGE_CORE": "ctrace"},
    )
    result = json.loads(output.strip().splitlines()[-1])
    fast = tracer == "none" and result["probes"]
    assert result["events"] == ("INSTRUCTION probes" if fast else "LINE events"), result
    # Line 1 ran with the module, before the windows: a window that runs code from a file also gets its module's lines.
    assert result["runs"] == [{"work.py": [1, 2, 3, 4, 5]}] * 3, result


def test_import_in_event_loop_with_patched_os(tmp_path) -> None:
    """A module imported inside a running event loop is instrumented without calling the os and
    os.path functions that blocking-call detectors (blockbuster) patch to raise there.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "sub" / "late").mkdir(parents=True)
    (root / "sub" / "late" / "__init__.py").write_text("")
    (root / "sub" / "late" / "work.py").write_text("def f(x):\n    y = x + 1\n    return y\n")
    # Imported through a symbolic link, so its path needs resolving.
    os.symlink(root / "sub", tmp_path / "linked_sub")
    _run_isolated(
        f"""
        import asyncio
        import os
        from pathlib import Path
        import sys

        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        sys.path.append(os.path.join(os.path.dirname(root), "linked_sub"))
        import pkg  # noqa: F401

        assert coverage.native_line_coverage_enabled()

        def refuse_in_event_loop(function):
            def wrapper(*args, **kwargs):
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    return function(*args, **kwargs)
                raise RuntimeError("blocking call to " + function.__name__)

            return wrapper

        for name in ("lstat", "stat", "readlink", "getcwd"):
            setattr(os, name, refuse_in_event_loop(getattr(os, name)))
        for name in ("islink", "abspath", "realpath", "relpath"):
            setattr(os.path, name, refuse_in_event_loop(getattr(os.path, name)))

        async def run():
            from late import work

            return work.f(1)

        with coverage.coverage_collection() as data:
            assert asyncio.run(run()) == 2
        bitmaps = dict(data.get_coverage_bitmaps(Path(root)))
        bitmap = bitmaps["/sub/late/work.py"]
        lines = {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
        assert lines == {{1, 2, 3}}, bitmaps
        coverage.uninstall_coverage()
        """
    )


_CHILD_SOURCES = {
    "pkg/__init__.py": "",
    "pkg/__main__.py": "import sys\n\nfrom pkg.cli import main\n\nsys.exit(main(sys.argv[1:]))\n",
    "pkg/cli.py": textwrap.dedent(
        """\
        import sys


        def main(argv):
            if argv[0] == "a":
                print("a")
            elif argv[0] == "b":
                print("b")
            elif argv[0] == "nested":
                import subprocess

                subprocess.run([sys.executable, "-m", "pkg", "a"], check=True)
            elif argv[0] == "wait":
                print("ready", flush=True)
                sys.stdin.readline()
            return 0
        """
    ),
    "scripts/tool.py": textwrap.dedent(
        """\
        def run():
            total = 0
            return total


        if __name__ == "__main__":
            run()
        """
    ),
}


def test_child_processes_and_runpy(tmp_path) -> None:
    """Python children started from a test's context report their lines to the test, whatever
    environment they are given; a child that outlives its test reports to the unowned lines; and
    module code run through runpy is recorded like imported code.
    """
    root = tmp_path / "repo"
    for name, source in _CHILD_SOURCES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(source)
    _run_isolated(
        f"""
        import os
        from pathlib import Path
        import runpy
        import subprocess
        import sys

        from ddtrace.internal.coverage import native_lines
        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        # The collector claims its sys.monitoring tool when it instruments the first module.
        sys.path.insert(0, root)
        import pkg  # noqa: F401

        assert coverage.native_line_coverage_enabled()

        def lines(bitmaps, report_path):
            for path, bitmap in bitmaps:
                if path == report_path:
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        def run_test(command, **kwargs):
            with coverage.coverage_collection() as data:
                subprocess.run([sys.executable, "-m", "pkg", command], cwd=root, check=True, **kwargs)
            return list(data.get_coverage_bitmaps(Path(root)))

        bitmaps = run_test("a")
        assert lines(bitmaps, "/pkg/cli.py") == {{1, 4, 5, 6, 16}}, bitmaps
        assert lines(bitmaps, "/pkg/__main__.py") == {{1, 3, 5}}, bitmaps
        directory = os.environ["_DD_COVERAGE_CHILD_DIR"]

        # A replaced environment, with str or bytes keys, and a grandchild.
        bitmaps = run_test("b", env={{"PATH": os.environ.get("PATH", "")}})
        assert lines(bitmaps, "/pkg/cli.py") == {{1, 4, 5, 7, 8, 16}}, bitmaps
        bitmaps = run_test("b", env={{b"PATH": os.environb.get(b"PATH", b"")}})
        assert lines(bitmaps, "/pkg/cli.py") == {{1, 4, 5, 7, 8, 16}}, bitmaps
        bitmaps = run_test("nested")
        assert lines(bitmaps, "/pkg/cli.py") == {{1, 4, 5, 6, 7, 9, 10, 12, 16}}, bitmaps

        # A child still running when its test ends reports to the unowned lines.
        with coverage.coverage_collection() as data:
            child = subprocess.Popen(
                [sys.executable, "-m", "pkg", "wait"], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE
            )
            assert child.stdout.readline() == b"ready\\n"
        child.communicate(b"\\n")
        assert lines(list(data.get_coverage_bitmaps(Path(root))), "/pkg/cli.py") == set()
        shared = coverage.get_shared_coverage_bitmaps()
        assert lines(shared["unowned"], "/pkg/cli.py") == {{1, 4, 5, 7, 9, 13, 14, 15, 16}}, shared

        # runpy runs code it compiled itself: the function lines are the test's, the module body
        # lines are initialiser lines, which the test gets for a file it touched.
        with coverage.coverage_collection() as data:
            runpy.run_path(os.path.join(root, "scripts", "tool.py"), run_name="__main__")
        assert lines(list(data.get_coverage_bitmaps(Path(root))), "/scripts/tool.py") == {{1, 2, 3, 6, 7}}

        coverage.uninstall_coverage()
        assert "_DD_COVERAGE_CHILD_DIR" not in os.environ
        assert native_lines._BOOTSTRAP_DIR not in os.environ.get("PYTHONPATH", "")
        assert not os.path.exists(directory)
        """
    )


_MULTIPROCESSING_WORK = textwrap.dedent(
    """\
    import os


    def write(path, text):
        with open(path, "w") as f:
            f.write(text)


    def square(x):
        return x * x


    def cube(x):
        return x * x * x


    def wait(started, event):
        started.set() or event.wait(60)
        return os.getpid()


    def nested(method, path):
        import multiprocessing

        child = multiprocessing.get_context(method).Process(target=write, args=(path, method))
        child.start()
        child.join(60)
        return child.exitcode
    """
)


def test_multiprocessing_children_run_for_the_test(tmp_path) -> None:
    """multiprocessing children report their lines to the test that started them, on every start
    method: processes, pools that a with block terminates, pools closed and joined, the default
    process pool executor, a process the test terminates, and the processes a child starts. A
    child that outlives its test reports to the unowned lines.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "work.py").write_text(_MULTIPROCESSING_WORK)
    _run_isolated(
        f"""
        import concurrent.futures
        import multiprocessing
        from multiprocessing import spawn
        import os
        from pathlib import Path
        import signal
        import sys

        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import work

        assert coverage.native_line_coverage_enabled()
        # The initialiser lines of work.py, which a test that touches the file gets.
        init = {{1, 4, 9, 13, 17, 22}}

        def lines(bitmaps):
            for path, bitmap in bitmaps:
                if path == "/pkg/work.py":
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        def run_test(function, *args):
            with coverage.coverage_collection() as data:
                function(*args)
            return lines(data.get_coverage_bitmaps(Path(root)))

        def process(method):
            target = os.path.join(root, method + ".txt")
            child = multiprocessing.get_context(method).Process(target=work.write, args=(target, method))
            child.start()
            child.join(60)
            assert child.exitcode == 0, child.exitcode

        def pool_with_block(method):
            # Leaving the block terminates the workers. One worker, which has started by then: CPython
            # drops a SIGTERM that reaches a fork child before its after-fork setup, and terminate()
            # would wait for that worker forever.
            with multiprocessing.get_context(method).Pool(1) as pool:
                assert pool.map(work.square, [2, 3]) == [4, 9]

        def pool_closed(method):
            pool = multiprocessing.get_context(method).Pool(2)
            assert pool.map(work.cube, [2, 3]) == [8, 27]
            pool.close()
            pool.join()

        def terminated(method):
            context = multiprocessing.get_context(method)
            started, event = context.Event(), context.Event()
            child = context.Process(target=work.wait, args=(started, event))
            child.start()
            # Line 18 has started: it sets started, then waits.
            assert started.wait(60)
            child.terminate()
            child.join(60)
            assert child.exitcode == -signal.SIGTERM, child.exitcode

        def nested(outer, inner):
            target = os.path.join(root, outer + "-" + inner + ".txt")
            child = multiprocessing.get_context(outer).Process(target=work.nested, args=(inner, target))
            child.start()
            child.join(60)
            assert child.exitcode == 0, child.exitcode
            assert Path(target).read_text() == inner

        for method in ("fork", "spawn", "forkserver"):
            assert run_test(process, method) == init | {{5, 6}}, method
            assert run_test(pool_with_block, method) == init | {{10}}, method
            assert run_test(pool_closed, method) == init | {{14}}, method
            assert run_test(terminated, method) == init | {{18}}, method

        # Not fork then forkserver: CPython fails it, as a fork child cannot use its parent's forkserver.
        for outer, inner in (("fork", "fork"), ("fork", "spawn"), ("spawn", "fork")):
            assert run_test(nested, outer, inner) == init | {{5, 6, 23, 25, 26, 27, 28}}, (outer, inner)

        def executor():
            with concurrent.futures.ProcessPoolExecutor(2) as pool:
                assert list(pool.map(work.cube, [2, 3])) == [8, 27]

        assert run_test(executor) == init | {{14}}

        # A child still running when its test ends reports to the unowned lines.
        context = multiprocessing.get_context("fork")
        started, event = context.Event(), context.Event()
        with coverage.coverage_collection() as data:
            child = context.Process(target=work.wait, args=(started, event))
            child.start()
            assert started.wait(60)
        event.set()
        child.join(60)
        assert lines(data.get_coverage_bitmaps(Path(root))) == set()
        assert lines(coverage.get_shared_coverage_bitmaps()["unowned"]) == {{18, 19}}

        # Native collection replaces the legacy child coverage: no pipe, nothing added for spawn children.
        assert "stowaway" not in spawn.get_preparation_data("child")
        assert getattr(multiprocessing.Process(), "_parent_conn", None) is None
        coverage.uninstall_coverage()
        """
    )


_POOL_WORK = textwrap.dedent(
    """\
    import signal
    import time


    def square(x):
        return x * x


    def cube(x):
        return x * x * x


    def sigterm_action():
        action = signal.getsignal(signal.SIGTERM)
        return action if action in (signal.SIG_DFL, signal.SIG_IGN) else type(action).__name__


    def cut_short(ready_path):
        open(ready_path, "w").close()
        time.sleep(60)
    """
)


def test_pool_workers_write_a_record_before_each_result(tmp_path) -> None:
    """A multiprocessing pool worker writes its record before it sends a result, when it ran lines
    since its last record, on every start method. A worker whose SIGTERM action was not a Python
    function before coverage keeps that action, so terminate() ends it at once and the lines of a
    task it cuts short are lost. A worker that inherits a Python handler keeps coverage's handler,
    which records them.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "work.py").write_text(_POOL_WORK)
    _run_isolated(
        f"""
        import multiprocessing
        import os
        from pathlib import Path
        import signal
        import sys
        import time

        from ddtrace.internal.coverage import native_lines
        from ddtrace.testing.internal.tracer_api import coverage

        exec({_WAIT_UNTIL_BLOCKED!r})
        # A runner may start this process with SIGTERM ignored: these cases need its default action.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import work

        assert coverage.native_line_coverage_enabled()
        # The initialiser lines of work.py, which a test that touches the file gets.
        init = {{1, 2, 5, 9, 13, 18}}

        def lines(bitmaps):
            for path, bitmap in bitmaps:
                if path == "/pkg/work.py":
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        def run_test(function, *args):
            with coverage.coverage_collection() as data:
                result = function(*args)
            return result, lines(data.get_coverage_bitmaps(Path(root)))

        def each_result(method):
            # The records each result adds, then the worker's SIGTERM action.
            added = []
            with multiprocessing.get_context(method).Pool(1) as pool:
                for function, args in ((work.square, (2,)), (work.square, (3,)), (work.cube, (2,))):
                    before = native_lines._linecov.records()
                    pool.apply(function, args)
                    added.append(native_lines._linecov.records() - before)
                action = pool.apply(work.sigterm_action)
            return added, action

        def cut_short(method):
            ready = os.path.join(root, method + "-ready")
            with multiprocessing.get_context(method).Pool(1) as pool:
                pool.apply(work.square, (2,))
                pool.apply_async(work.cut_short, (ready,))
                deadline = time.monotonic() + 60
                while not os.path.exists(ready) and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert os.path.exists(ready)
                # The worker is in line 20.
                wait_until_blocked(pool._pool[0].pid)
            os.unlink(ready)

        for method in ("fork", "spawn", "forkserver"):
            # The second square runs no line the worker has not run.
            (added, action), recorded = run_test(each_result, method)
            assert added == [1, 0, 1], (method, added)
            assert action == signal.SIG_DFL, (method, action)
            assert recorded == init | {{6, 10, 14, 15}}, (method, recorded)
            # Lines 19 and 20 run in the task that leaving the block cuts short.
            _, recorded = run_test(cut_short, method)
            assert recorded == init | {{6}}, (method, recorded)

        def on_sigterm(signum, frame):
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

        # A fork worker inherits the test process's handler: coverage's handler writes the record first.
        signal.signal(signal.SIGTERM, on_sigterm)
        try:
            (added, action), recorded = run_test(each_result, "fork")
            assert added == [1, 0, 1], added
            assert action == "method", action
            assert recorded == init | {{6, 10, 14, 15}}, recorded
            _, recorded = run_test(cut_short, "fork")
            assert recorded == init | {{6, 19, 20}}, recorded
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        coverage.uninstall_coverage()
        """
    )


_STARTING_SOURCE = textwrap.dedent(
    """\
    import os
    import time


    def target():
        pass


    ready = os.environ.get("STARTING_READY")
    if ready:
        open(ready, "w").close()
        time.sleep(60)
    """
)


def test_spawn_child_terminated_before_its_run(tmp_path) -> None:
    """A spawn child that SIGTERM ends while it unpickles its process, which imports the module of its
    target, reports the lines it ran to the test that started it.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "starting.py").write_text(_STARTING_SOURCE)
    _run_isolated(
        f"""
        import multiprocessing
        import os
        from pathlib import Path
        import signal
        import sys
        import time

        from ddtrace.testing.internal.tracer_api import coverage

        exec({_WAIT_UNTIL_BLOCKED!r})
        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import starting

        def lines(bitmaps):
            for path, bitmap in bitmaps:
                if path == "/pkg/starting.py":
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        # Set after the import above: only the child's import waits.
        ready = os.path.join(root, "ready")
        os.environ["STARTING_READY"] = ready
        with coverage.coverage_collection() as data:
            child = multiprocessing.get_context("spawn").Process(target=starting.target)
            child.start()
            deadline = time.monotonic() + 60
            while not os.path.exists(ready) and time.monotonic() < deadline:
                time.sleep(0.01)
            # The child is in line 12.
            wait_until_blocked(child.pid)
            child.terminate()
            child.join(60)
        assert child.exitcode == -signal.SIGTERM, child.exitcode
        # Lines 11 and 12 run only in the child, in the import that unpickling its process starts.
        assert lines(data.get_coverage_bitmaps(Path(root))) == {{1, 2, 5, 9, 10, 11, 12}}
        coverage.uninstall_coverage()
        """
    )


_SIGTERM_HOOK_SOURCE = textwrap.dedent(
    """\
    import os
    import signal


    def on_sigterm(signum, frame):
        open(os.environ["HOOK_SIGTERM"], "w").close()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)


    if os.environ.get("HOOK_SIGTERM") and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
        signal.signal(signal.SIGTERM, on_sigterm)
    """
)


def test_spawn_child_terminated_before_its_run_keeps_startup_hook_handler(tmp_path) -> None:
    """A start-up hook of a spawn child that handles SIGTERM only while the signal has its default
    action still does, and still gets the signal when the child records its lines on SIGTERM.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "starting.py").write_text(_STARTING_SOURCE)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "sitecustomize.py").write_text(_SIGTERM_HOOK_SOURCE)
    _run_isolated(
        f"""
        import multiprocessing
        import os
        from pathlib import Path
        import signal
        import sys
        import time

        from ddtrace.testing.internal.tracer_api import coverage

        exec({_WAIT_UNTIL_BLOCKED!r})
        # After the bootstrap directory, as another tool's start-up hook would be.
        os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [{str(hooks)!r}, os.environ.get("PYTHONPATH")]))
        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import starting

        def lines(bitmaps):
            for path, bitmap in bitmaps:
                if path == "/pkg/starting.py":
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        ready = os.path.join(root, "ready")
        handled = os.path.join(root, "handled")
        os.environ["STARTING_READY"] = ready
        os.environ["HOOK_SIGTERM"] = handled
        with coverage.coverage_collection() as data:
            child = multiprocessing.get_context("spawn").Process(target=starting.target)
            child.start()
            deadline = time.monotonic() + 60
            while not os.path.exists(ready) and time.monotonic() < deadline:
                time.sleep(0.01)
            wait_until_blocked(child.pid)
            child.terminate()
            child.join(60)
        assert child.exitcode == -signal.SIGTERM, child.exitcode
        assert os.path.exists(handled)
        assert lines(data.get_coverage_bitmaps(Path(root))) == {{1, 2, 5, 9, 10, 11, 12}}
        coverage.uninstall_coverage()
        """
    )


_RUNNING_SOURCE = textwrap.dedent(
    """\
    import os
    import signal
    import time


    def on_sigterm(signum, frame):
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)


    # A handler of the program's, set when the module is imported and the test asks for it.
    if os.path.exists(os.path.join(os.path.dirname(__file__), "set-handler")):
        signal.signal(signal.SIGTERM, on_sigterm)


    def run(ready):
        open(ready, "w").close()
        time.sleep(60)
    """
)


def test_child_terminated_during_its_run_writes_the_run_lines(tmp_path) -> None:
    """A spawn or forkserver child that SIGTERM ends early in its run reports the lines of its run to
    the test that started it, then dies of the signal: through the handler coverage set before the
    child unpickled its process, or through the one that takes over from a handler the program set
    while it did.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "running.py").write_text(_RUNNING_SOURCE)
    _run_isolated(
        f"""
        import multiprocessing
        import os
        from pathlib import Path
        import signal
        import sys
        import time

        from ddtrace.testing.internal.tracer_api import coverage

        exec({_WAIT_UNTIL_BLOCKED!r})
        # A runner may start this process with SIGTERM ignored: these cases need its default action.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import running

        assert coverage.native_line_coverage_enabled()
        init = {{1, 2, 3, 6, 12, 16}}

        def lines(bitmaps):
            for path, bitmap in bitmaps:
                if path == "/pkg/running.py":
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        def terminated_in_run(method):
            # The child's exit code and the test's lines.
            ready = os.path.join(root, method + "-ready")
            with coverage.coverage_collection() as data:
                child = multiprocessing.get_context(method).Process(target=running.run, args=(ready,))
                child.start()
                try:
                    deadline = time.monotonic() + 60
                    while not os.path.exists(ready) and time.monotonic() < deadline:
                        time.sleep(0.01)
                    assert os.path.exists(ready), method
                    # The child is in line 18.
                    wait_until_blocked(child.pid)
                    child.terminate()
                    child.join(30)
                finally:
                    if child.is_alive():
                        child.kill()
                        child.join()
            os.unlink(ready)
            return child.exitcode, lines(data.get_coverage_bitmaps(Path(root)))

        for method in ("spawn", "forkserver"):
            code, recorded = terminated_in_run(method)
            assert code == -signal.SIGTERM, (method, code)
            assert recorded == init | {{17, 18}}, (method, recorded)

        # Made after the import above: only the children's imports set the program's handler.
        open(os.path.join(root, "pkg", "set-handler"), "w").close()
        code, recorded = terminated_in_run("spawn")
        assert code == -signal.SIGTERM, code
        assert recorded == init | {{13, 17, 18}}, recorded
        # A forkserver child records its run only: line 13 runs before it.
        code, recorded = terminated_in_run("forkserver")
        assert code == -signal.SIGTERM, code
        assert recorded == init | {{17, 18}}, recorded
        coverage.uninstall_coverage()
        """
    )


_FORK_WORK = textwrap.dedent(
    """\
    import os
    import time


    def after_fork():
        return "after"


    def in_grandchild():
        return "grandchild"


    def until_signalled(ready_fd):
        os.write(ready_fd, b"r") and time.sleep(60)


    def in_python_child():
        return "python child"


    def late(read_fd):
        os.read(read_fd, 1)
        return "late"
    """
)


def test_forked_processes_run_for_the_test(tmp_path) -> None:
    """A process forked from the test process, or from a Python child of a test, reports the lines
    it runs after the fork to the test that ran the fork, however it ends: through os._exit(), a
    normal exit, SIGTERM at its default action, or a handler that lets it go on. So do the
    processes it forks or starts in turn. Another signal at its default action ends it without a
    record. A forked process that outlives its test reports to the unowned lines.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "work.py").write_text(_FORK_WORK)
    _run_isolated(
        f"""
        import os
        from pathlib import Path
        import posix
        import signal
        import subprocess
        import sys
        import threading

        from ddtrace.testing.internal.tracer_api import coverage

        # A runner may start this process with SIGHUP ignored (nohup): these cases need the default actions.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        root = os.path.realpath({str(root)!r})
        assert os._exit is posix._exit
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import work

        assert coverage.native_line_coverage_enabled()
        # The initialiser lines of work.py, which a test that touches the file gets.
        init = {{1, 2, 5, 9, 13, 17, 21}}

        def lines(bitmaps):
            for path, bitmap in bitmaps:
                if path == "/pkg/work.py":
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        def run_test(function, *args):
            with coverage.coverage_collection() as data:
                function(*args)
            return lines(data.get_coverage_bitmaps(Path(root)))

        def exit_code(pid):
            return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])

        def bare_fork():
            pid = os.fork()
            if pid == 0:
                work.after_fork()
                os._exit(0)
            assert exit_code(pid) == 0

        def forkpty():
            pid, fd = os.forkpty()
            if pid == 0:
                work.after_fork()
                os._exit(0)
            try:
                while os.read(fd, 1024):
                    pass
            except OSError:
                pass
            os.close(fd)
            assert exit_code(pid) == 0

        def fork_of_a_fork():
            pid = os.fork()
            if pid == 0:
                grandchild = os.fork()
                if grandchild == 0:
                    work.in_grandchild()
                    os._exit(0)
                os.waitpid(grandchild, 0)
                work.after_fork()
                os._exit(0)
            assert exit_code(pid) == 0

        def fork_from_a_thread():
            pids = []

            def fork():
                pid = os.fork()
                if pid == 0:
                    work.after_fork()
                    os._exit(0)
                pids.append(pid)

            thread = threading.Thread(target=fork)
            thread.start()
            thread.join()
            assert exit_code(pids[0]) == 0

        def signalled(signum):
            read_fd, write_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(read_fd)
                work.after_fork()
                work.until_signalled(write_fd)
            os.close(write_fd)
            assert os.read(read_fd, 1) == b"r"
            os.close(read_fd)
            os.kill(pid, signum)
            assert exit_code(pid) == -signum

        def handler_lets_it_go_on():
            ready_read, ready_write = os.pipe()
            go_read, go_write = os.pipe()
            previous = signal.signal(signal.SIGTERM, lambda signum, frame: None)
            try:
                pid = os.fork()
                if pid == 0:
                    work.after_fork()
                    os.write(ready_write, b"r")
                    # Line 22 waits for the go below, after the signal.
                    work.late(go_read)
                    os._exit(0)
                assert os.read(ready_read, 1) == b"r"
                os.kill(pid, signal.SIGTERM)
                os.write(go_write, b"g")
                assert exit_code(pid) == 0
            finally:
                signal.signal(signal.SIGTERM, previous)
                for fd in (ready_read, ready_write, go_read, go_write):
                    os.close(fd)

        def fork_in_a_python_child(end):
            code = (
                "import os\\nfrom pkg import work\\nwork.in_python_child()\\npid = os.fork()\\n"
                "if pid == 0:\\n    work.after_fork()\\n    " + end + "\\nos.waitpid(pid, 0)\\n"
            )
            subprocess.run([sys.executable, "-c", code], cwd=root, check=True)

        def python_child_of_a_fork():
            pid = os.fork()
            if pid == 0:
                code = "from pkg import work\\nwork.in_python_child()"
                status = subprocess.run([sys.executable, "-c", code], cwd=root).returncode
                work.after_fork()
                os._exit(status)
            assert exit_code(pid) == 0

        # Lines 6, 10, 14, 18, 22 and 23 run only in the forked processes and their children.
        assert run_test(bare_fork) == init | {{6}}
        assert run_test(forkpty) == init | {{6}}
        assert run_test(fork_of_a_fork) == init | {{6, 10}}
        assert run_test(fork_from_a_thread) == init | {{6}}
        assert run_test(signalled, signal.SIGTERM) == init | {{6, 14}}
        assert run_test(signalled, signal.SIGHUP) == set()
        assert run_test(handler_lets_it_go_on) == init | {{6, 22, 23}}
        assert run_test(fork_in_a_python_child, "os._exit(0)") == init | {{6, 18}}
        assert run_test(fork_in_a_python_child, "raise SystemExit(0)") == init | {{6, 18}}
        assert run_test(python_child_of_a_fork) == init | {{6, 18}}

        # A forked process still running when its test ends reports to the unowned lines.
        read_fd, write_fd = os.pipe()
        with coverage.coverage_collection() as data:
            pid = os.fork()
            if pid == 0:
                work.late(read_fd)
                os._exit(0)
        os.write(write_fd, b"g")
        assert exit_code(pid) == 0
        assert lines(data.get_coverage_bitmaps(Path(root))) == set()
        assert lines(coverage.get_shared_coverage_bitmaps()["unowned"]) == {{22, 23}}

        coverage.uninstall_coverage()
        assert os._exit is posix._exit
        """
    )


_BLOCKED_WORK = textwrap.dedent(
    """\
    import os
    import select
    import time


    def after_fork():
        return "after"


    def in_sleep(ready_fd):
        os.write(ready_fd, b"r") and time.sleep(60)


    def in_select(ready_fd, read_fd):
        os.write(ready_fd, b"r") and select.select([read_fd], [], [], 60)


    def go_on(ready_fd, read_fd):
        os.write(ready_fd, b"r")
        os.read(read_fd, 1)
        return "went on"
    """
)


def test_forked_process_blocked_in_a_call_ends_on_sigterm(tmp_path) -> None:
    """SIGTERM ends a forked process blocked in a call that a signal interrupts, such as
    time.sleep() or select(), at once: the process writes its record, then dies of the signal. A
    forked process in which SIGTERM is ignored, from before its fork or by its own code, goes on.
    SIGHUP, which coverage does not handle, ends it at once without a record.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "work.py").write_text(_BLOCKED_WORK)
    _run_isolated(
        f"""
        import os
        from pathlib import Path
        import signal
        import sys
        import time

        from ddtrace.testing.internal.tracer_api import coverage

        exec({_WAIT_UNTIL_BLOCKED!r})
        # A runner may start this process with signals ignored (nohup): these cases need the default actions.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import work

        assert coverage.native_line_coverage_enabled()
        init = {{1, 2, 3, 6, 10, 14, 18}}

        def lines(bitmaps):
            for path, bitmap in bitmaps:
                if path == "/pkg/work.py":
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        def send(signum, block, ignore_in_child=False):
            # The forked process's exit code, the seconds from the signal to its end, and the test's lines.
            ready_read, ready_write = os.pipe()
            go_read, go_write = os.pipe()
            with coverage.coverage_collection() as data:
                pid = os.fork()
                if pid == 0:
                    os.close(ready_read)
                    os.close(go_write)
                    work.after_fork()
                    if ignore_in_child:
                        signal.signal(signum, signal.SIG_IGN)
                    block(ready_write, go_read)
                    os._exit(0 if signal.getsignal(signum) == signal.SIG_IGN else 1)
                os.close(ready_write)
                os.close(go_read)
                # Empty if the process ended before it was ready.
                assert os.read(ready_read, 1) == b"r"
                wait_until_blocked(pid)
                start = time.monotonic()
                os.kill(pid, signum)
                if block is work.go_on:
                    # An ignored signal is discarded when sent, so the process reads this after it.
                    os.write(go_write, b"g")
                status = os.waitpid(pid, 0)[1]
                elapsed = time.monotonic() - start
            os.close(ready_read)
            os.close(go_write)
            return os.waitstatus_to_exitcode(status), elapsed, lines(data.get_coverage_bitmaps(Path(root)))

        def sleep(ready_fd, read_fd):
            work.in_sleep(ready_fd)

        # At once: long before the 60 s call ends.
        for block, line in ((sleep, 11), (work.in_select, 15)):
            code, elapsed, recorded = send(signal.SIGTERM, block)
            assert code == -signal.SIGTERM, code
            assert elapsed < 10.0, elapsed
            assert recorded == init | {{7, line}}, recorded

        code, elapsed, recorded = send(signal.SIGHUP, sleep)
        assert code == -signal.SIGHUP, code
        assert elapsed < 10.0, elapsed
        assert recorded == set(), recorded

        # The process ignores SIGTERM from its own code.
        code, _, recorded = send(signal.SIGTERM, work.go_on, ignore_in_child=True)
        assert code == 0, code
        assert recorded == init | {{7, 19, 20, 21}}, recorded

        # The test process ignores SIGTERM when it forks: so does the forked process.
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            code, _, recorded = send(signal.SIGTERM, work.go_on)
        finally:
            signal.signal(signal.SIGTERM, previous)
        assert code == 0, code
        assert recorded == init | {{7, 19, 20, 21}}, recorded

        coverage.uninstall_coverage()
        """
    )


_GRANDCHILD_WORK = textwrap.dedent(
    """\
    import os
    import signal
    import time


    def in_grandchild(ready_fd):
        os.write(ready_fd, b"r") and time.sleep(60)


    def fork_and_terminate(chain):
        if chain:
            previous = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, lambda signum, frame: previous(signum, frame))
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            in_grandchild(write_fd)
            os._exit(0)
        os.read(read_fd, 1)
        os.kill(pid, signal.SIGTERM)
        raise SystemExit(-os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
    """
)


def test_process_forked_from_a_multiprocessing_child_ends_on_sigterm(tmp_path) -> None:
    """A process forked from a fork child of multiprocessing writes its record on SIGTERM and dies
    of the signal, also under a handler of the program's that calls the one it replaced.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "work.py").write_text(_GRANDCHILD_WORK)
    _run_isolated(
        f"""
        import multiprocessing
        import os
        from pathlib import Path
        import signal
        import sys

        from ddtrace.testing.internal.tracer_api import coverage

        # A runner may start this process with SIGTERM ignored: these cases need its default action.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import work

        assert coverage.native_line_coverage_enabled()
        init = {{1, 2, 3, 6, 10}}

        def lines(bitmaps):
            for path, bitmap in bitmaps:
                if path == "/pkg/work.py":
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        for chain, chain_lines in ((False, set()), (True, {{12, 13}})):
            with coverage.coverage_collection() as data:
                child = multiprocessing.get_context("fork").Process(target=work.fork_and_terminate, args=(chain,))
                child.start()
                child.join(60)
            # The child exits with the signal number that ended its forked process.
            assert child.exitcode == signal.SIGTERM, (chain, child.exitcode)
            # Lines 7 and 17 run only in the process the child forks.
            expected = init | {{7, 11, 14, 15, 16, 17, 19, 20, 21}} | chain_lines
            assert lines(data.get_coverage_bitmaps(Path(root))) == expected, chain

        coverage.uninstall_coverage()
        """
    )


_WATCHDOG_WORK = textwrap.dedent(
    """\
    import os
    import signal
    import threading
    import time


    def blocked(ready, seconds):
        threading.Thread(target=threading.Event().wait, daemon=True).start()
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        open(ready, "w").close()
        time.sleep(seconds)


    def exit_7(signum, frame):
        os._exit(7)


    def handled(ready, seconds):
        signal.signal(signal.SIGTERM, exit_7)
        blocked(ready, seconds)


    def waiting(ready, go):
        open(ready, "w").close()
        go.wait(60)
        return "went on"


    def ignoring(ready, go):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        return waiting(ready, go)
    """
)

# Starts a child that runs a function of pkg/work.py, sends it SIGTERM once it is ready and blocked in a call, and
# returns its exit code, its wait status for os.fork, the seconds from the signal to its end, and the test's lines in
# pkg/work.py.
_WATCHDOG_DRIVER = """
    import multiprocessing
    import os
    from pathlib import Path
    import signal
    import sys
    import time

    from ddtrace.testing.internal.tracer_api import coverage

    exec({wait!r})
    # A runner may start this process with SIGTERM ignored: these cases need its default action.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    root = os.path.realpath({root!r})
    coverage.install_coverage(Path(root))
    sys.path.insert(0, root)
    from pkg import work

    assert coverage.native_line_coverage_enabled()
    init = {{1, 2, 3, 4, 7, 14, 18, 23, 29}}
    ready = os.path.join(root, "ready")

    def lines(bitmaps):
        for path, bitmap in bitmaps:
            if path == "/pkg/work.py":
                return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
        return set()

    def wait_for_ready():
        deadline = time.monotonic() + 60
        while not os.path.exists(ready) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert os.path.exists(ready)
        os.unlink(ready)

    def reap(pid):
        # The wait status of a forked process, which is killed if it has not ended 30 s from now.
        deadline = time.monotonic() + 30
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                return status
            if time.monotonic() > deadline:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                raise AssertionError("still running 30 s after the signal")
            time.sleep(0.005)

    def run(method, target, args=(), before_signal=None, after_signal=None):
        with coverage.coverage_collection() as data:
            status = None
            if method == "os.fork":
                pid = os.fork()
                if pid == 0:
                    try:
                        target(ready, *args)
                    finally:
                        os._exit(0)
                try:
                    if before_signal is not None:
                        before_signal()
                    wait_for_ready()
                    wait_until_blocked(pid)
                    start = time.monotonic()
                    os.kill(pid, signal.SIGTERM)
                    if after_signal is not None:
                        after_signal()
                except BaseException:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    raise
                status = reap(pid)
                code = os.waitstatus_to_exitcode(status)
            else:
                child = multiprocessing.get_context(method).Process(target=target, args=(ready, *args))
                child.start()
                try:
                    if before_signal is not None:
                        before_signal()
                    wait_for_ready()
                    wait_until_blocked(child.pid)
                    start = time.monotonic()
                    child.terminate()
                    if after_signal is not None:
                        after_signal()
                    child.join(30)
                finally:
                    if child.is_alive():
                        child.kill()
                        child.join()
                        raise AssertionError(method + " child still running after the signal")
                code = child.exitcode
            elapsed = time.monotonic() - start
        return code, status, elapsed, lines(data.get_coverage_bitmaps(Path(root)))
"""


def _watchdog_repo(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "work.py").write_text(_WATCHDOG_WORK)
    return root


def _watchdog_driver(root) -> str:
    return _WATCHDOG_DRIVER.format(root=str(root), wait=_WAIT_UNTIL_BLOCKED)


@_LINUX_ONLY
def test_sigterm_watchdog_ends_a_child_whose_handler_cannot_start(tmp_path) -> None:
    """A child whose SIGTERM handler, which writes its record, cannot start because its main thread
    stays in a call no signal interrupts ends as the default action would have ended it: killed by
    SIGTERM, about 100 ms after the signal, without its record. Here the main thread blocks SIGTERM, so
    the signal reaches another thread while the main thread sleeps.
    """
    root = _watchdog_repo(tmp_path)
    _run_isolated(
        _watchdog_driver(root)
        + """
    for method in ("spawn", "forkserver", "fork", "os.fork"):
        code, status, elapsed, recorded = run(method, work.blocked, (20,))
        assert code == -signal.SIGTERM, (method, code)
        if status is not None:
            assert os.WIFSIGNALED(status) and not os.WCOREDUMP(status), (method, status)
        # Not before the watchdog's delay, and long before the 20 s sleep ends, when the handler would run.
        assert 0.1 <= elapsed < 5.0, (method, elapsed)
        # Lines of a child the watchdog ends: lost by design.
        assert recorded == set(), (method, recorded)

    coverage.uninstall_coverage()
    """
    )


def test_sigterm_watchdog_leaves_program_handlers_alone(tmp_path) -> None:
    """A SIGTERM handler of the program's runs as it would without coverage, however long the main
    thread takes to reach it: one set in the child after coverage's, and one coverage's handler
    calls, inherited from the parent or set by a start-up hook, even one that compares equal to
    SIG_DFL and whose attributes of a bound method raise.
    """
    root = _watchdog_repo(tmp_path)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "sitecustomize.py").write_text(_SIGTERM_HOOK_SOURCE)
    _run_isolated(
        _watchdog_driver(root)
        + f"""
    # Set in the child, in place of coverage's handler.
    for method in ("spawn", "forkserver", "fork", "os.fork"):
        code, _, elapsed, _ = run(method, work.handled, (1.0,))
        assert code == 7, (method, code)
        assert elapsed > 0.5, (method, elapsed)

    # Inherited from the parent: coverage's handler writes the record, then calls it.
    for method in ("fork", "os.fork"):
        signal.signal(signal.SIGTERM, work.exit_7)
        try:
            code, _, elapsed, recorded = run(
                method, work.blocked, (1.0,), before_signal=lambda: signal.signal(signal.SIGTERM, signal.SIG_DFL)
            )
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        assert code == 7, (method, code)
        assert elapsed > 0.5, (method, elapsed)
        assert init | {{8, 9, 10, 11}} <= recorded, (method, recorded)

    class EqualToEverything:
        def __eq__(self, other):
            return True

        __hash__ = object.__hash__

        @property
        def __self__(self):
            raise RuntimeError("not a bound method")

        @property
        def __func__(self):
            raise RuntimeError("not a bound method")

        def __call__(self, signum, frame):
            os._exit(7)

    # Inherited from the parent, equal to SIG_DFL by its own __eq__, and raising when read as a bound method.
    for method in ("fork", "os.fork"):
        signal.signal(signal.SIGTERM, EqualToEverything())
        try:
            code, _, elapsed, recorded = run(
                method, work.blocked, (1.0,), before_signal=lambda: signal.signal(signal.SIGTERM, signal.SIG_DFL)
            )
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        assert code == 7, (method, code)
        assert elapsed > 0.5, (method, elapsed)
        assert init | {{8, 9, 10, 11}} <= recorded, (method, recorded)

    # Set by a start-up hook of a spawn child while SIGTERM has its default action. The hook goes after
    # the bootstrap directory, as another tool's start-up hook would: ahead of it, it would shadow it.
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), {str(hooks)!r}]))
    handled = os.path.join(root, "handled")
    os.environ["HOOK_SIGTERM"] = handled
    try:
        code, _, elapsed, recorded = run("spawn", work.blocked, (1.0,))
    finally:
        del os.environ["HOOK_SIGTERM"]
    assert code == -signal.SIGTERM, code
    assert elapsed > 0.5, elapsed
    assert os.path.exists(handled)
    assert init | {{8, 9, 10, 11}} <= recorded, recorded

    coverage.uninstall_coverage()
    """
    )


def test_sigterm_watchdog_leaves_an_ignored_sigterm_alone(tmp_path) -> None:
    """A child in which SIGTERM is ignored, from before it starts or by its own code, goes on when
    terminate() sends the signal, and writes its record when its run ends.
    """
    root = _watchdog_repo(tmp_path)
    _run_isolated(
        _watchdog_driver(root)
        + """
    def go_on(go):
        # Long enough for the signal to arrive; an ignored signal is discarded when sent.
        time.sleep(0.3)
        go.set()

    for method in ("spawn", "fork"):
        go = multiprocessing.get_context(method).Event()
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            code, _, _, recorded = run(
                method,
                work.waiting,
                (go,),
                before_signal=lambda: signal.signal(signal.SIGTERM, signal.SIG_DFL),
                after_signal=lambda: go_on(go),
            )
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        assert code == 0, (method, code)
        assert recorded == init | {24, 25, 26}, (method, recorded)

    for method in ("spawn", "forkserver", "fork"):
        go = multiprocessing.get_context(method).Event()
        code, _, _, recorded = run(method, work.ignoring, (go,), after_signal=lambda: go_on(go))
        assert code == 0, (method, code)
        assert recorded == init | {24, 25, 26, 30, 31}, (method, recorded)

    coverage.uninstall_coverage()
    """
    )


@_LINUX_ONLY
def test_sigterm_watchdog_arms_disarms_and_stays_in_its_process(tmp_path) -> None:
    """The watchdog arms only over a Python SIGTERM handler that replaced the default action: over
    CPython's handler, learned when told to right after signal.signal() set it, or over its own. Once
    armed, a SIGTERM whose Python handler has not stopped the watchdog 100 ms later ends the process,
    killed by SIGTERM; later signals do not restart the delay, a signal during the handler does not
    start it again, and arming it again during the delay keeps the delay. A forked process does not run
    the watchdog its parent armed unless it arms its own, and does not arm over a handler set in C.
    """
    _run_isolated(
        "exec(%r)\n" % _WAIT_UNTIL_BLOCKED
        + textwrap.dedent(
            """
        import faulthandler
        import os
        import select
        import signal
        import threading
        import time

        from ddtrace.internal.coverage import _linecov

        # A runner may start this process with SIGTERM ignored: these cases need its default action.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        assert _linecov.sigterm_has_default_action() is True
        assert _linecov.arm_sigterm_watchdog(True) is False
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        assert _linecov.sigterm_has_default_action() is False
        assert _linecov.arm_sigterm_watchdog(True) is False
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        # The signal module does not see a handler set in C.
        devnull = open(os.devnull, "w")
        faulthandler.register(signal.SIGTERM, file=devnull)
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        assert _linecov.sigterm_has_default_action() is False
        faulthandler.unregister(signal.SIGTERM)
        assert _linecov.sigterm_has_default_action() is True

        def slow_handler(disarm):
            calls = []

            def handler(signum, frame):
                # Stops the watchdog on its first call only: a later SIGTERM that started the watchdog
                # again would then end the process.
                if disarm and not calls:
                    _linecov.disarm_sigterm_watchdog()
                calls.append(signum)
                time.sleep(0.5)
                os._exit(7)

            return handler

        def run(setup, signals=(0.0,), wait=None):
            # Forks a process that runs setup, then waits in wait(), or else in time.sleep(). Once the
            # process is in that wait, sends it SIGTERM at each delay until it ends, and returns its wait
            # status, the seconds from the first signal to its end, and the number of signals sent. The
            # process is killed if it has not ended 30 s after the first signal.
            ready_read, ready_write = os.pipe()
            pid = os.fork()
            if pid == 0:
                try:
                    os.close(ready_read)
                    setup()
                    os.write(ready_write, b"r")
                    while True:
                        if wait is None:
                            time.sleep(60)
                        else:
                            wait()
                finally:
                    os._exit(1)
            os.close(ready_write)
            try:
                # Empty when the process ended before it was ready.
                assert select.select([ready_read], [], [], 30)[0] and os.read(ready_read, 1) == b"r"
                wait_until_blocked(pid)
                start = time.monotonic()
                for sent, delay in enumerate(signals):
                    time.sleep(max(0.0, start + delay - time.monotonic()))
                    done, status = os.waitpid(pid, os.WNOHANG)
                    if done:
                        return status, time.monotonic() - start, sent
                    os.kill(pid, signal.SIGTERM)
                while time.monotonic() < start + 30:
                    done, status = os.waitpid(pid, os.WNOHANG)
                    if done:
                        return status, time.monotonic() - start, len(signals)
                    time.sleep(0.005)
                raise AssertionError("still running 30 s after the first signal")
            except BaseException:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                raise
            finally:
                os.close(ready_read)

        def killed(status):
            return os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGTERM and not os.WCOREDUMP(status)

        def armed(disarm):
            signal.signal(signal.SIGTERM, slow_handler(disarm))
            assert _linecov.arm_sigterm_watchdog(True) is True

        def armed_and_blocked():
            armed(True)
            threading.Thread(target=threading.Event().wait, daemon=True).start()
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})

        def blocked_run(signals=(0.0,)):
            # The handler cannot start: the main thread blocks SIGTERM and waits for good, and another
            # thread gets the signal.
            return run(armed_and_blocked, signals, wait=threading.Event().wait)

        def learned_when_told():
            signal.signal(signal.SIGTERM, slow_handler(True))
            # Until told to learn it, CPython's handler is as foreign as a handler set in C.
            assert _linecov.arm_sigterm_watchdog(False) is False
            assert _linecov.arm_sigterm_watchdog(True) is True

        def rearmed_during_the_delay(report):
            # As when a record's handler takes over from another's just after a SIGTERM: the new handler
            # is set and the watchdog armed again, 50 ms into the delay, before the first handler stopped
            # it. The first handler writes when it started, what arm returned, then the time every 5 ms.
            def first(signum, frame):
                os.write(report, b"started %r\\n" % time.monotonic())
                time.sleep(0.05)
                signal.signal(signal.SIGTERM, slow_handler(False))
                os.write(report, b"armed %r\\n" % _linecov.arm_sigterm_watchdog(True))
                for _ in range(400):
                    os.write(report, b"%r\\n" % time.monotonic())
                    time.sleep(0.005)

            signal.signal(signal.SIGTERM, first)
            assert _linecov.arm_sigterm_watchdog(True) is True

        def rearmed_run():
            # The wait status and the words of the report of rearmed_during_the_delay. A first handler that
            # starts more than 50 ms after the signal ends before it arms again: then the case runs again, up
            # to three times.
            for _ in range(3):
                report_read, report_write = os.pipe()
                try:
                    status, _, _ = run(lambda: rearmed_during_the_delay(report_write))
                finally:
                    os.close(report_write)
                with os.fdopen(report_read) as f:
                    report = f.read().split()
                if "armed" in report:
                    return status, report
            raise AssertionError("three times, the first handler started too late to arm again")

        def under_a_handler_set_in_c():
            armed(True)
            # faulthandler's handler calls the one it replaced, the watchdog's, and the watchdog's calls
            # CPython's only.
            faulthandler.register(signal.SIGTERM, file=devnull, chain=True)
            assert _linecov.arm_sigterm_watchdog(False) is False
            assert _linecov.arm_sigterm_watchdog(True) is False

        # The handler stops the watchdog as its first step.
        status, _, _ = run(lambda: armed(True))
        assert os.waitstatus_to_exitcode(status) == 7, status
        status, _, _ = run(learned_when_told)
        assert os.waitstatus_to_exitcode(status) == 7, status
        status, _, _ = run(under_a_handler_set_in_c)
        assert os.waitstatus_to_exitcode(status) == 7, status
        # A second SIGTERM during the handler, which does not stop the watchdog again, does not start it again.
        status, _, _ = run(lambda: armed(True), signals=(0.0, 0.2))
        assert os.waitstatus_to_exitcode(status) == 7, status
        # A handler that does not stop it is cut short, once the delay has passed.
        status, elapsed, _ = run(lambda: armed(False))
        assert killed(status), status
        assert elapsed >= 0.1, elapsed
        # Arming it again during the delay keeps the delay: otherwise nothing would end the process. The
        # delay ends at most 100 ms after the first handler started; a new delay would end 100 ms after the
        # second arm, at least 150 ms after it started. The bound between the two leaves 25 ms for the end.
        status, report = rearmed_run()
        assert killed(status), status
        assert report[0] == "started" and report[2:4] == ["armed", "True"], report
        started, beats = float(report[1]), [float(word) for word in report[4:]]
        assert not beats or beats[-1] < started + 0.125, (started, beats)
        # The handler cannot start.
        status, elapsed, _ = blocked_run()
        assert killed(status), status
        assert elapsed >= 0.1, elapsed
        # Later signals do not restart the delay: with a restart, the process would outlive the last one.
        signals = [i * 0.05 for i in range(11)]
        status, elapsed, sent = blocked_run(signals)
        assert killed(status), status
        assert elapsed >= 0.1, elapsed
        assert sent < len(signals), sent

        def arms_its_own():
            assert _linecov.arm_sigterm_watchdog(False) is True

        def stands_down():
            assert _linecov.arm_sigterm_watchdog(False) is False

        # Armed in this process, with a handler that does not stop it: a forked process inherits the
        # handlers, not the watchdog.
        armed(False)
        try:
            status, _, _ = run(lambda: None)
            assert os.waitstatus_to_exitcode(status) == 7, status
            status, elapsed, _ = run(arms_its_own)
            assert killed(status), status
            assert elapsed >= 0.1, elapsed
            # Under a handler set in C that calls the watchdog's, a forked process does not arm: the
            # watchdog's handler would call that handler, which calls the watchdog's again.
            faulthandler.register(signal.SIGTERM, file=devnull, chain=True)
            status, _, _ = run(stands_down)
            assert os.waitstatus_to_exitcode(status) == 7, status
        finally:
            faulthandler.unregister(signal.SIGTERM)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        """
        )
    )


_NATIVE_HANDLER_WORK = textwrap.dedent(
    """\
    import faulthandler
    import os
    import select
    import signal
    import time


    def in_grandchild(ready_fd, go_fd):
        os.write(ready_fd, b"r")
        os.read(go_fd, 1)
        return "went on"


    def wait(pid):
        # The wait status of pid, which is killed if it has not ended 30 s from now.
        deadline = time.monotonic() + 30
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                return status
            if time.monotonic() > deadline:
                os.kill(pid, signal.SIGKILL)
                deadline = float("inf")
            time.sleep(0.005)


    def fork_and_terminate(chain, dump_path, blocked):
        # Over coverage's SIGTERM handler, as a library that sets its handler in C would.
        faulthandler.register(signal.SIGTERM, file=open(dump_path, "w"), chain=chain)
        ready_read, ready_write = os.pipe()
        go_read, go_write = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(ready_read)
            os.close(go_write)
            in_grandchild(ready_write, go_read)
            os._exit(0)
        os.close(ready_write)
        if select.select([ready_read], [], [], 30)[0] and os.read(ready_read, 1):
            # Once the process waits in line 10.
            blocked(pid)
            os.kill(pid, signal.SIGTERM)
            # Without chain, faulthandler's handler returns, and the process goes on once told to. With
            # chain, the process has ended by now: the read end held here keeps the write from failing.
            time.sleep(0.3)
            os.write(go_write, b"g")
        os.close(go_read)
        return -os.waitstatus_to_exitcode(wait(pid))
    """
)


def test_sigterm_record_leaves_a_handler_set_in_c_in_place(tmp_path) -> None:
    """A SIGTERM handler set in C, as faulthandler's, stays in place and runs as it would without
    coverage. Set in the parent before a fork, it keeps coverage's handler out of the forked process,
    which then writes no record when the signal ends it. Set over coverage's handler in a forked
    process, it keeps coverage's watchdog out of the processes that one forks: with chain, faulthandler
    calls coverage's handler, which writes the record before the default action ends the process;
    without, the process goes on and writes its record when it exits.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "native.py").write_text(_NATIVE_HANDLER_WORK)
    _run_isolated(
        f"""
        import faulthandler
        import os
        from pathlib import Path
        import select
        import signal
        import sys
        import time

        from ddtrace.testing.internal.tracer_api import coverage

        exec({_WAIT_UNTIL_BLOCKED!r})
        # A runner may start this process with SIGTERM ignored: these cases need its default action.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import native

        assert coverage.native_line_coverage_enabled()
        init = {{1, 2, 3, 4, 5, 8, 14, 27}}

        def lines(bitmaps):
            for path, bitmap in bitmaps:
                if path == "/pkg/native.py":
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        def reap(pid):
            # The wait status of a forked process, which is killed if it has not ended 30 s from now.
            deadline = time.monotonic() + 30
            while True:
                done, status = os.waitpid(pid, os.WNOHANG)
                if done:
                    return status
                if time.monotonic() > deadline:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    raise AssertionError("still running 30 s after the fork")
                time.sleep(0.005)

        def dumped(path):
            # Whether faulthandler's handler ran: it writes the stack of the thread the signal stopped.
            with open(path) as f:
                return "most recent call first" in f.read()

        # Set in this process before the fork.
        dump = os.path.join(root, "dump")
        with open(dump, "w") as dump_file:
            faulthandler.register(signal.SIGTERM, file=dump_file, chain=True)
            try:
                ready_read, ready_write = os.pipe()
                go_read, go_write = os.pipe()
                with coverage.coverage_collection() as data:
                    pid = os.fork()
                    if pid == 0:
                        os.close(ready_read)
                        os.close(go_write)
                        native.in_grandchild(ready_write, go_read)
                        os._exit(0)
                    os.close(ready_write)
                    os.close(go_read)
                    if select.select([ready_read], [], [], 30)[0] and os.read(ready_read, 1):
                        # The process waits in line 10.
                        wait_until_blocked(pid)
                        os.kill(pid, signal.SIGTERM)
                    status = reap(pid)
                os.close(ready_read)
                os.close(go_write)
            finally:
                faulthandler.unregister(signal.SIGTERM)
        assert os.waitstatus_to_exitcode(status) == -signal.SIGTERM, status
        assert dumped(dump)
        assert lines(data.get_coverage_bitmaps(Path(root))) == set()

        # Set over coverage's handler in a forked process, which forks the process that gets the signal.
        forked = {{29, 30, 31, 32, 33, 38, 39, 41, 42, 45, 46, 47, 48}}
        waited = set(range(16, 25))
        for chain, code, grandchild in (
            (True, signal.SIGTERM, {{9, 10, 34, 35, 36}}),
            (False, 0, {{9, 10, 11, 34, 35, 36, 37}}),
        ):
            dump = os.path.join(root, "dump-%s" % chain)
            with coverage.coverage_collection() as data:
                pid = os.fork()
                if pid == 0:
                    os._exit(native.fork_and_terminate(chain, dump, wait_until_blocked))
                status = reap(pid)
            # The forked process exits with the number of the signal that ended the one it forked.
            assert os.waitstatus_to_exitcode(status) == code, (chain, status)
            assert dumped(dump), chain
            expected = init | forked | grandchild
            recorded = lines(data.get_coverage_bitmaps(Path(root)))
            assert expected <= recorded <= expected | waited, (chain, recorded)

        coverage.uninstall_coverage()
        """
    )


_EXITING_SOURCE = textwrap.dedent(
    """\
    import atexit
    import os
    import posix
    import sys

    marker = sys.argv[1]
    atexit.register(lambda: open(marker, "w").close())
    buffered = open(marker + ".buffered", "w")
    buffered.write("unflushed")
    print(os._exit is posix._exit, flush=True)
    sys.stdout.write("unflushed")
    os._exit(3)
    """
)


def test_exit_wrapper_is_exit_without_a_forked_record(tmp_path) -> None:
    """While child processes are followed, os._exit() is a wrapper that first writes the record of
    a forked process. In a process with no such record, the test process or a Python child that is
    not forked, it does what os._exit() does: the process ends with the status given, runs no exit
    handler and flushes no buffer.
    """
    root = tmp_path / "repo"
    root.mkdir()
    (root / "first.py").write_text("")
    (root / "exiting.py").write_text(_EXITING_SOURCE)
    _run_isolated(
        f"""
        import os
        from pathlib import Path
        import subprocess
        import sys

        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        exiting = os.path.join(root, "exiting.py")
        # A test that runs exiting.py with the arguments after it. The collector starts at the first
        # module of the workspace, and following at the first test.
        test_process = (
            "import runpy, sys\\n"
            "from pathlib import Path\\n"
            "from ddtrace.testing.internal.tracer_api import coverage\\n"
            "coverage.install_coverage(Path(%r))\\n"
            "sys.path.insert(0, %r)\\n"
            "import first\\n"
            "assert coverage.native_line_coverage_enabled()\\n"
            "sys.argv = sys.argv[1:]\\n"
            "with coverage.coverage_collection():\\n"
            "    runpy.run_path(sys.argv[0], run_name='__main__')\\n" % (root, root)
        )

        def outcome(name, command):
            # The exit code, the output, whether the exit handler ran, and what the open file holds.
            marker = os.path.join(root, name)
            result = subprocess.run(command + [marker], cwd=root, capture_output=True, text=True, timeout=60)
            with open(marker + ".buffered") as f:
                return result.returncode, result.stdout, os.path.exists(marker), f.read()

        assert outcome("plain", [sys.executable, exiting]) == (3, "True\\n", False, "")
        assert outcome("test", [sys.executable, "-c", test_process, exiting]) == (3, "False\\n", False, "")

        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        import first  # noqa: F401
        assert coverage.native_line_coverage_enabled()
        with coverage.coverage_collection():
            assert outcome("child", [sys.executable, exiting]) == (3, "False\\n", False, "")
        coverage.uninstall_coverage()
        """,
        # The test process that exits through os._exit() leaves its state directory here.
        env={"TMPDIR": str(tmp_path)},
    )


def test_exec_wrapper_behaves_like_exec() -> None:
    """The builtins.exec replacement passes module code to the callback, and is otherwise exec():
    same name, signature, documentation and pickling, and the caller's namespace without globals.
    """
    _run_isolated(
        """
        import builtins
        import inspect
        import pickle

        from ddtrace.internal.coverage import _linecov

        original = builtins.exec
        wrapper = _linecov.wrap_exec(original)
        assert _linecov.wrap_exec(original) is wrapper
        assert (wrapper.__name__, wrapper.__qualname__, wrapper.__module__) == ("exec", "exec", "builtins")
        assert inspect.signature(wrapper) == inspect.signature(original)
        assert wrapper.__doc__ == original.__doc__
        builtins.exec = wrapper
        assert pickle.loads(pickle.dumps(wrapper)) is wrapper

        seen = []
        _linecov.set_exec_callback(seen.append)
        code = compile("x = 1", "/nonexistent/module.py", "exec")
        exec(code)
        assert x == 1  # noqa: F821
        exec("y = 2")
        assert y == 2  # noqa: F821
        # Code compiled from a string has a "<...>" file name, and is not passed.
        assert seen == [code]

        def probe(run):
            namespace = {}
            run("caller = __name__", None, namespace)
            run("local = 3")
            return namespace["caller"], sorted(locals())

        assert probe(wrapper) == probe(original)

        _linecov.set_exec_callback(None)
        exec(code)
        assert seen == [code]
        """
    )


_MODELS_SOURCE = """\
import os

if os.environ.get("MODELS_CHECKING"):
    MODE = "checking"
else:
    MODE = "runtime"


def build(n):
    return list(range(n))
"""


def test_code_run_outside_the_import_hooks(tmp_path) -> None:
    """Module code that a loader compiles and runs itself is recorded like imported code: here a
    sys.meta_path finder ahead of the import hooks, and spec_from_file_location() with exec_module(),
    which runs the module body again on its other branch.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "corpus").mkdir()
    (root / "corpus" / "models.py").write_text(_MODELS_SOURCE)
    _run_isolated(
        f"""
        import importlib.abc
        import importlib.util
        import os
        from pathlib import Path
        import sys

        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        # The collector claims its sys.monitoring tool when it instruments the first module.
        sys.path.insert(0, root)
        import pkg  # noqa: F401

        assert coverage.native_line_coverage_enabled()

        class SourceImporter(importlib.abc.MetaPathFinder, importlib.abc.Loader):
            # Compiles the sources up front and runs the code objects itself, as pydantic's
            # benchmark corpus importer does.
            def __init__(self, directory):
                self.codes = {{
                    "corpus_" + path.stem: compile(path.read_text(), str(path), "exec")
                    for path in Path(directory).glob("*.py")
                }}

            def find_spec(self, fullname, path=None, target=None):
                return importlib.util.spec_from_loader(fullname, self) if fullname in self.codes else None

            def create_module(self, spec):
                return None

            def exec_module(self, module):
                exec(self.codes[module.__name__], module.__dict__)

        sys.meta_path.insert(0, SourceImporter(os.path.join(root, "corpus")))

        def lines(bitmaps, report_path):
            for path, bitmap in bitmaps:
                if path == report_path:
                    return {{i * 8 + b for i, byte in enumerate(bitmap) for b in range(8) if byte & (0x80 >> b)}}
            return set()

        with coverage.coverage_collection() as data:
            import corpus_models

            corpus_models.build(2)
        assert lines(list(data.get_coverage_bitmaps(Path(root))), "/corpus/models.py") == {{1, 3, 6, 9, 10}}

        # The module body runs again under another name, on its other branch. Its lines join the
        # file's initialiser lines, which a test that touches the file afterwards gets.
        with coverage.coverage_collection():
            spec = importlib.util.spec_from_file_location("models_checking", os.path.join(root, "corpus", "models.py"))
            module = importlib.util.module_from_spec(spec)
            os.environ["MODELS_CHECKING"] = "1"
            spec.loader.exec_module(module)
            del os.environ["MODELS_CHECKING"]
        assert module.MODE == "checking"
        with coverage.coverage_collection() as data:
            corpus_models.build(3)
        assert lines(list(data.get_coverage_bitmaps(Path(root))), "/corpus/models.py") == {{1, 3, 4, 6, 9, 10}}

        coverage.uninstall_coverage()
        """
    )


_GENERATED_SOURCE = """\
def render(name):
    return "<p>" + name + "</p>"


result = render("x")
"""


def test_only_python_source_files_are_recorded(tmp_path) -> None:
    """Template engines such as Jinja compile code named after the template file, with the line
    numbers of the generated code, so only .py files are recorded, by the test and by its children.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "helper.py").write_text(_GENERATED_SOURCE)
    (root / "templates").mkdir()
    (root / "templates" / "page.html").write_text("<p>{{ name }}</p>\n")
    _run_isolated(
        f"""
        import os
        from pathlib import Path
        import subprocess
        import sys

        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        # The collector claims its sys.monitoring tool when it instruments the first module.
        sys.path.insert(0, root)
        import pkg  # noqa: F401

        assert coverage.native_line_coverage_enabled()
        source = Path(root, "pkg", "helper.py").read_text()
        template = os.path.join(root, "templates", "page.html")
        helper = os.path.join(root, "pkg", "helper.py")
        # The same code compiled twice: under a template's name, as Jinja does, and under a .py name.
        run_both = "exec(compile(%r, %r, 'exec'), {{}}); exec(compile(%r, %r, 'exec'), {{}})" % (
            source,
            template,
            source,
            helper,
        )

        with coverage.coverage_collection() as data:
            exec(run_both, {{}})
        paths = [path for path, _ in data.get_coverage_bitmaps(Path(root))]
        assert "/pkg/helper.py" in paths and "/templates/page.html" not in paths, paths

        with coverage.coverage_collection() as data:
            subprocess.run([sys.executable, "-c", run_both], check=True)
        paths = [path for path, _ in data.get_coverage_bitmaps(Path(root))]
        assert "/pkg/helper.py" in paths and "/templates/page.html" not in paths, paths

        coverage.uninstall_coverage()
        """
    )


_PLUGIN_SOURCE = """\
PREFIX = "hello"


def hello(name):
    words = [PREFIX, name]
    return " ".join(words)


GREETING = hello("module")
"""


def test_modules_loaded_from_other_files_record_the_file(tmp_path) -> None:
    """A module that an import loader runs from a file that is not Python source records its file,
    as line 0 and with no lines, in each window that runs code the module defines. What runs while
    the module is imported records nothing: its body, and the call the body makes.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "plugins").mkdir()
    (root / "plugins" / "greet.dsl").write_text(_PLUGIN_SOURCE)
    (root / "plugins" / "answer.dsl").write_text("ANSWER = 42\n")
    _run_isolated(
        f"""
        import importlib.abc
        import importlib.machinery
        import importlib.util
        import os
        from pathlib import Path
        import sys

        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        # The collector claims its sys.monitoring tool when it instruments the first module.
        sys.path.insert(0, root)
        import pkg  # noqa: F401

        assert coverage.native_line_coverage_enabled()

        class PluginFinder(importlib.abc.MetaPathFinder):
            # Loads <name> from plugins/<name>.dsl, Python source in a file not named .py.
            def find_spec(self, fullname, path=None, target=None):
                candidate = os.path.join(root, "plugins", fullname + ".dsl")
                if not os.path.exists(candidate):
                    return None
                loader = importlib.machinery.SourceFileLoader(fullname, candidate)
                return importlib.util.spec_from_file_location(fullname, candidate, loader=loader)

        # Behind the import hooks, which wrap the loader it returns.
        sys.meta_path.append(PluginFinder())

        def bitmaps(data):
            return dict(data.get_coverage_bitmaps(Path(root)))

        with coverage.coverage_collection() as data:
            import answer
            import greet
        assert greet.GREETING == "hello module"
        assert not {{"/plugins/answer.dsl", "/plugins/greet.dsl"}} & set(bitmaps(data)), bitmaps(data)

        for name in ("a", "b"):
            with coverage.coverage_collection() as data:
                assert greet.hello(name) == "hello " + name
            assert bitmaps(data).get("/plugins/greet.dsl") == b"\\x80", bitmaps(data)

        # Reading the modules' globals runs none of their code.
        with coverage.coverage_collection() as data:
            assert greet.PREFIX == "hello" and answer.ANSWER == 42
        assert not {{"/plugins/answer.dsl", "/plugins/greet.dsl"}} & set(bitmaps(data)), bitmaps(data)

        coverage.uninstall_coverage()
        """
    )


_FAILING_PLUGIN_SOURCE = """\
from pkg import registry


def published():
    return "published"


registry.FUNCTIONS.append(published)
raise RuntimeError("the plugin fails")
"""


def test_module_from_another_file_whose_import_fails_is_not_recorded(tmp_path) -> None:
    """A module that an import loader runs from a file that is not Python source, and whose body
    raises, leaves no code to record: a function it published before it raised records nothing, even
    once a module of the same name is imported from a .py file.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "registry.py").write_text("FUNCTIONS = []\n")
    (root / "plugins").mkdir()
    (root / "plugins" / "m.dsl").write_text(_FAILING_PLUGIN_SOURCE)
    _run_isolated(
        f"""
        import importlib
        import importlib.abc
        import importlib.machinery
        import importlib.util
        import os
        from pathlib import Path
        import sys

        from ddtrace.internal.coverage.code import ModuleCodeCollector
        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        sys.path.insert(0, root)
        from pkg import registry

        assert coverage.native_line_coverage_enabled()

        class PluginFinder(importlib.abc.MetaPathFinder):
            # Loads <name> from plugins/<name>.dsl, Python source in a file not named .py.
            def find_spec(self, fullname, path=None, target=None):
                candidate = os.path.join(root, "plugins", fullname + ".dsl")
                if not os.path.exists(candidate):
                    return None
                loader = importlib.machinery.SourceFileLoader(fullname, candidate)
                return importlib.util.spec_from_file_location(fullname, candidate, loader=loader)

        # Behind the import hooks, which wrap the loader it returns.
        sys.meta_path.append(PluginFinder())

        def bitmaps(data):
            return dict(data.get_coverage_bitmaps(Path(root)))

        try:
            import m
        except RuntimeError:
            pass
        else:
            raise AssertionError("the plugin was imported")
        assert not ModuleCodeCollector._instance._file_only_code
        (published,) = registry.FUNCTIONS

        # A module of the same name, from a .py file that the path finder finds first.
        with open(os.path.join(root, "m.py"), "w") as f:
            f.write("VALUE = 1\\n")
        importlib.invalidate_caches()
        import m

        assert m.VALUE == 1
        with coverage.coverage_collection() as data:
            assert published() == "published"
        assert "/plugins/m.dsl" not in bitmaps(data), bitmaps(data)

        coverage.uninstall_coverage()
        """
    )


def test_modules_from_other_files_through_one_loader_record_their_files(tmp_path) -> None:
    """Modules that one loader instance runs from files that are not Python source, as zipimport
    runs the modules of an archive, each record their own file.
    """
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "plugins").mkdir()
    (root / "plugins" / "first.dsl").write_text("def first():\n    return 1\n")
    (root / "plugins" / "second.dsl").write_text("def second():\n    return 2\n")
    _run_isolated(
        f"""
        import importlib.abc
        import importlib.util
        import os
        from pathlib import Path
        import sys

        from ddtrace.testing.internal.tracer_api import coverage

        root = os.path.realpath({str(root)!r})
        coverage.install_coverage(Path(root))
        # The collector claims its sys.monitoring tool when it instruments the first module.
        sys.path.insert(0, root)
        import pkg  # noqa: F401

        assert coverage.native_line_coverage_enabled()

        class PluginLoader(importlib.abc.SourceLoader):
            # Loads every plugin, from plugins/<name>.dsl.
            def get_filename(self, fullname):
                return os.path.join(root, "plugins", fullname + ".dsl")

            def get_data(self, path):
                with open(path, "rb") as f:
                    return f.read()

        class PluginFinder(importlib.abc.MetaPathFinder):
            loader = PluginLoader()

            def find_spec(self, fullname, path=None, target=None):
                candidate = self.loader.get_filename(fullname)
                if not os.path.exists(candidate):
                    return None
                return importlib.util.spec_from_file_location(fullname, candidate, loader=self.loader)

        # Behind the import hooks, which wrap the loader it returns.
        sys.meta_path.append(PluginFinder())

        def bitmaps(data):
            return dict(data.get_coverage_bitmaps(Path(root)))

        import first
        import second

        with coverage.coverage_collection() as data:
            assert first.first() == 1 and second.second() == 2
        found = bitmaps(data)
        assert found.get("/plugins/first.dsl") == b"\\x80", found
        assert found.get("/plugins/second.dsl") == b"\\x80", found

        coverage.uninstall_coverage()
        """
    )


def test_isolated_asyncio_test_case_runs_in_the_test_context(tmp_path) -> None:
    """unittest's IsolatedAsyncioTestCase runs setUp, the test method and tearDown in a copy of the
    contextvars context taken when the test case is created, which pytest does at collection. Their
    lines are still the test's.
    """
    (tmp_path / "async_helper.py").write_text(
        "def in_set_up():\n"
        "    value = 1\n"
        "    return value\n"
        "\n"
        "\n"
        "async def in_test():\n"
        "    value = 2\n"
        "    return value\n"
        "\n"
        "\n"
        "def in_tear_down():\n"
        "    value = 3\n"
        "    return value\n"
    )
    (tmp_path / "test_async_case.py").write_text(
        "import unittest\n"
        "\n"
        "import async_helper\n"
        "\n"
        "\n"
        "class TestCase(unittest.IsolatedAsyncioTestCase):\n"
        "    async def asyncSetUp(self):\n"
        "        async_helper.in_set_up()\n"
        "\n"
        "    async def test_one(self):\n"
        "        await async_helper.in_test()\n"
        "\n"
        "    def tearDown(self):\n"
        "        async_helper.in_tear_down()\n"
    )
    output = _run_isolated(
        _RECORDING_SCRIPT % "test_async_case.py",
        cwd=tmp_path,
        env={"DD_API_KEY": "test-key", "DD_CIVISIBILITY_FLAKY_RETRY_ENABLED": "false"},
    )
    records = json.loads(output.strip().splitlines()[-1])
    assert len(records) == 1, records
    files = records[0]["files"]
    helper = next((v for k, v in files.items() if k.endswith("async_helper.py")), [])
    test = next((v for k, v in files.items() if k.endswith("test_async_case.py")), [])
    assert {2, 3, 7, 8, 12, 13} <= set(helper), files
    assert {8, 11, 14} <= set(test), files


def test_threads_a_test_starts_run_for_the_test(tmp_path) -> None:
    """A thread a test starts runs for the test. From Python 3.14 a thread runs its target in a
    context that its start() creates, empty by default, or in one the caller passes. A context the
    caller passes gets the test's native context when it names none, and no other variable.
    """
    (tmp_path / "thread_helper.py").write_text(
        "import contextvars\n"
        "\n"
        "\n"
        "def in_thread(results):\n"
        "    value = 4\n"
        "    results.append(value)\n"
        "\n"
        "\n"
        "def context_names(names):\n"
        "    names.extend(var.name for var in contextvars.copy_context())\n"
    )
    (tmp_path / "test_threads.py").write_text(
        textwrap.dedent(
            """\
            import contextvars
            import json
            import sys
            import threading

            import pytest

            import thread_helper


            def test_plain_thread():
                results = []
                thread = threading.Thread(target=thread_helper.in_thread, args=(results,))
                thread.start()
                thread.join()
                assert results == [4]


            @pytest.mark.skipif(sys.version_info < (3, 14), reason="threads take a context from 3.14")
            def test_thread_with_its_own_context():
                names = []
                thread = threading.Thread(
                    target=thread_helper.context_names, args=(names,), context=contextvars.Context()
                )
                thread.start()
                thread.join()
                with open("names.json", "w") as f:
                    json.dump(names, f)
            """
        )
    )
    output = _run_isolated(
        _RECORDING_SCRIPT % "test_threads.py",
        cwd=tmp_path,
        env={"DD_API_KEY": "test-key", "DD_CIVISIBILITY_FLAKY_RETRY_ENABLED": "false"},
    )
    records = json.loads(output.strip().splitlines()[-1])
    helper = next((v for k, v in records[0]["files"].items() if k.endswith("thread_helper.py")), [])
    assert {5, 6} <= set(helper), records
    if sys.version_info >= (3, 14):
        assert json.loads((tmp_path / "names.json").read_text()) == ["ddtrace_coverage_native_context"]
