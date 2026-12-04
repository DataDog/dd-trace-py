# ruff: noqa: E402
import ast
import base64
from collections.abc import Generator
import contextlib
import copy
import functools
import importlib
from itertools import product
import json
import logging
import os
from os.path import split
from os.path import splitext
from pathlib import Path
import platform
import random
import subprocess
import sys
from tempfile import NamedTemporaryFile
from tempfile import TemporaryDirectory
import time
from typing import Any
from typing import Callable
from typing import Optional
from typing import Union
from unittest import TestCase
from unittest import mock
from uuid import uuid4
import warnings

from _pytest.compat import getfuncargnames
import pytest

import ddtrace

# DEV: Consumed by detect_service() during ddtrace import above; unset now so
# it doesn't leak into tests (e.g. unit tests that call detect_service directly).
# Save it so pytest_configure can propagate the correct value to xdist workers
# (the suitespec may set this to the suite-level service, e.g. tests.tracer;
# detect_service(sys.argv) under ddtest would pick the first file's subpackage).
# All ddtest-specific logic is in _ddtest_conftest_helpers so it can be removed
# cleanly if ddtest support is dropped.
from tests._ddtest_conftest_helpers import pop_and_seed_inferred_service


_inferred_service_env = pop_and_seed_inferred_service()


from ddtrace.internal import _service_state
from ddtrace.internal import core
from ddtrace.internal.core import ContextVarKey
from ddtrace.internal.core import crashtracking
from ddtrace.internal.remoteconfig.client import RemoteConfigClient
from ddtrace.internal.remoteconfig.worker import RemoteConfigPoller
from ddtrace.internal.remoteconfig.worker import remoteconfig_poller
from ddtrace.internal.service import ServiceStatus
from ddtrace.internal.service import ServiceStatusError
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.telemetry import TelemetryWriter
from ddtrace.internal.utils.formats import parse_tags_str
from ddtrace.internal.utils.version import parse_version
from ddtrace.internal.writer import AgentWriterInterface
from tests import utils
from tests.subprocesstest import DDTRACE_RUN
from tests.subprocesstest import DEFAULT_TIMEOUT
from tests.subprocesstest import ProcessResult
from tests.subprocesstest import PythonProcess
from tests.subprocesstest import check_scenario_outcome
from tests.subprocesstest import run_process
from tests.utils import TracerSpanContainer
from tests.utils import request_token
from tests.utils import scoped_tracer
from tests.utils import snapshot_context as _snapshot_context


try:
    from pytest import StashKey
except ImportError:
    StashKey = None

try:
    from _pytest.nodeid import NodeId
except ImportError:
    # pytest < 9.2 has no structured node ids
    NodeId = None


code_to_pyc = getattr(importlib._bootstrap_external, "_code_to_timestamp_pyc")


DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME = "ddtrace_subprocess_dir"
ITR_UNSKIPPABLE_REASON = "datadog_itr_unskippable"
ITR_UNSKIPPABLE_DDTRACE_MARKERS = ("subprocess", "snapshot")

# Stash keys for storing original test name and nodeid before Python version suffix is added
# For pytest >= 7.1.0, use StashKey; for older versions, use attribute names
if StashKey:
    original_test_name_key = StashKey[str]()
    original_test_nodeid_key = StashKey[str]()
else:
    # Fallback attribute names for pytest < 7.1.0
    original_test_name_key = "_ddtrace_original_name"
    original_test_nodeid_key = "_ddtrace_original_nodeid"


def get_original_test_name(request_or_item):
    """Get the original test name (before Python version suffix was added).

    Works with both pytest >= 7.1.0 (using stash) and older versions (using attributes).

    Args:
        request_or_item: Either a pytest.FixtureRequest or pytest.Item

    Returns:
        The original test name string, or the current name if not found
    """
    if hasattr(request_or_item, "node"):
        # It's a FixtureRequest
        item = request_or_item.node
    else:
        # It's an Item
        item = request_or_item

    if StashKey:
        # pytest >= 7.1.0: use stash
        return item.stash.get(original_test_name_key, item.name)
    else:
        # pytest < 7.1.0: use attribute
        return getattr(item, original_test_name_key, item.name)


# Hack to try and capture more logging data from pytest failing on `internal` jobs on
# pytest shutdown. This is a temporary workaround until we can figure out... why....
# OSError: [Errno 9] Bad file descriptor
if os.environ.get("CI") == "true":
    try:
        from _pytest.capture import FDCapture

        original_done = FDCapture.done

        @functools.wraps(FDCapture.done)
        def wrapped_done(self) -> None:
            try:
                original_done(self)
            except Exception as e:
                import traceback

                # Write to stderr since pytest captures and hides stdout by default
                sys.stderr.write("Failed to close FDCapture: %s\n" % e)
                traceback.print_exc()

                sys.stderr.write(f"FDCapture: {self!r}\n")
                for name in ("_state", "tmpfile", "syscapture", "targetfd", "targetfd_save", "targetfd_invalid"):
                    value = "<unknown>"
                    try:
                        value = getattr(self, name, "<unknown>")
                    except Exception:
                        pass
                    sys.stderr.write(f"FDCapture.{name}: {value!r}\n")

                for name in ("targetfd", "targetfd_save", "targetfd_invalid"):
                    try:
                        # Try to see if the file descriptor is valid, and if so print the file name from /proc/self/fd
                        fd = getattr(self, name)
                        if fd is not None:
                            try:
                                fd_path = os.readlink(f"/proc/self/fd/{fd}")
                                sys.stderr.write(f"FDCapture.{name} path: {fd_path!r}\n")
                            except Exception:
                                sys.stderr.write(f"FDCapture.{name} path: unknown or invalid\n")
                        else:
                            sys.stderr.write(f"FD: {name} is None\n")
                    except Exception as e:
                        sys.stderr.write(f"Failed to get FDCapture.{name}, error: {e}\n")
                sys.stderr.flush()

                # Try to mark the state as done anyways....
                try:
                    self._state = "done"
                except Exception:
                    pass

        FDCapture.done = wrapped_done
    except Exception as e:
        print("Failed to wrap FDCapture", e)


def pytest_configure(config):
    # Keep ordinary test traffic out of concurrent snapshots. Child pytest runs
    # must retain an inherited snapshot token.
    headers = parse_tags_str(os.environ.get("_DD_TRACE_WRITER_ADDITIONAL_HEADERS", ""))
    token = headers.get("X-Datadog-Test-Session-Token")
    if token is None:
        token = headers["X-Datadog-Test-Session-Token"] = uuid4().hex
        os.environ["_DD_TRACE_WRITER_ADDITIONAL_HEADERS"] = ",".join(f"{k}:{v}" for k, v in headers.items())
    writer = ddtrace.tracer._span_aggregator.writer
    if (
        ddtrace.tracer.start_span != ddtrace.tracer._start_span_after_shutdown
        and isinstance(writer, AgentWriterInterface)
        and getattr(writer, "_test_session_token", None) != token
    ):
        writer.set_test_session_token(token)
    config.addinivalue_line(
        "markers", "snapshot(*args, **kwargs): mark test to run as a snapshot test which sends traces to the test agent"
    )
    # DEV: Propagate the inferred service name to xdist workers so detect_service()
    # returns the same result there as on the controller, even though workers run
    # as "python -c ..." and have sys.argv=['-c']. Workers inherit this env var at
    # spawn time; detect_service() short-circuits on it during ddtrace's import-time
    # calls in the worker, then conftest pops it so it never leaks into test code.
    # Only set when xdist workers are actually being spawned (numprocesses > 0 or
    # 'auto') and only from the controller (workers have PYTEST_XDIST_WORKER set).
    if not os.environ.get("PYTEST_XDIST_WORKER") and getattr(config.option, "numprocesses", 0):
        if _inferred_service_env:
            os.environ["_DD_PYTEST_XDIST_INFERRED_SERVICE"] = _inferred_service_env
        else:
            from ddtrace.internal.settings._inferred_base_service import detect_service as _detect_service

            _inferred = _detect_service(sys.argv)
            if _inferred:
                os.environ["_DD_PYTEST_XDIST_INFERRED_SERVICE"] = _inferred


@pytest.fixture(autouse=True, scope="function")
def remove_git_repo_url_from_test_env():
    """
    Remove DD_GIT_REPOSITORY_URL from tests while keeping it for the pytest plugin.

    The pytest plugin reads this env var during initialization to collect git metadata,
    but individual tests shouldn't see it (to avoid unexpected span tags in assertions).
    """
    import ddtrace.internal.gitmetadata

    # Clear the repository URL from the config cache
    ddtrace.internal.gitmetadata.config.repository_url = ""

    # Clear the repository URL from the global cache tuple if it exists
    # The tuple is (repository_url, commit_sha, main_package)
    if ddtrace.internal.gitmetadata._GITMETADATA_TAGS is not None:
        _, commit_sha, main_package = ddtrace.internal.gitmetadata._GITMETADATA_TAGS
        ddtrace.internal.gitmetadata._GITMETADATA_TAGS = ("", commit_sha, main_package)

    # Remove the env var so it doesn't get re-read
    os.environ.pop("DD_GIT_REPOSITORY_URL", None)
    yield


@pytest.fixture
def use_dummy_writer():
    yield True


@pytest.fixture
def auto_enable_crashtracking():
    # Crashtracking is only supported on linux right now
    # TODO: Default to `True` when Windows and Darwin are supported
    # is_available is False when the native crashtracker isn't compiled in.
    # setup.py compiles it through 3.15 (sys.version_info < (3, 16)).
    yield platform.system() == "Linux" and crashtracking.is_available


@pytest.fixture(autouse=True)
def enable_crashtracking(auto_enable_crashtracking):
    if auto_enable_crashtracking:
        crashtracking.start()
        assert crashtracking.is_started()
    yield


@pytest.fixture
def tracer(use_dummy_writer):
    with scoped_tracer(use_dummy_writer) as tracer:
        yield tracer


@pytest.fixture
def test_spans(tracer):
    container = TracerSpanContainer(tracer)
    yield container
    container.reset()


@pytest.fixture
def otel_thread_context():
    """Publish the global tracer's context to the OpenTelemetry thread context, as ddtrace-run does.

    Request it before patching integrations: some install their context-switch fallbacks only when
    a listener exists at patch time.
    """
    from ddtrace.internal.opentelemetry import thread_context_product

    thread_context_product.start()
    yield
    thread_context_product.stop()


@pytest.fixture(autouse=True)
def clear_context_after_every_test():
    try:
        yield
    finally:
        ctx = core.get_current_value(ContextVarKey.APM)
        if ctx is not None:
            warnings.warn(f"Context was not cleared after test, expected None, got {ctx}")
        core.set_current_value(ContextVarKey.APM, None)


@pytest.fixture(autouse=True)
def restore_user_provided_service_state():
    """
    Restore the user-provided service flag after each test.

    Each Config() call sets this process-wide flag from the current environment. The svc.user and
    svc.auto process tags and the _dd.svc_src span tag use the flag. Without this fixture, a test
    that calls Config() with DD_SERVICE set changes these tags for the tests that run after it in
    the same worker.
    """
    original = _service_state._is_user_provided_service
    yield
    _service_state._is_user_provided_service = original


def create_ddtrace_subprocess_dir_and_return_test_pyfile(tmpdir):
    # TODO(mabdinur): remove and replace with python_process(code) or python_process.start(code).
    runner = PythonProcess(Path(str(tmpdir)) / DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME)
    path = runner._source("")
    return tmpdir.join(DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME, path.name)


@pytest.fixture
def run_python_code_in_subprocess(python_process):
    # TODO(mabdinur): remove and replace with python_process(code).
    return python_process


@pytest.fixture
def ddtrace_run_python_code_in_subprocess(python_process):
    # TODO(mabdinur): remove and replace with python_process(code, ddtrace_run=True).
    return functools.partial(python_process, ddtrace_run=True)


@pytest.fixture
def python_process(tmp_path):
    return PythonProcess(tmp_path / DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME)


@pytest.fixture(autouse=True)
def snapshot(request):
    marks = [m for m in request.node.iter_markers(name="snapshot")]
    if marks:
        snap = marks[0]
        # Copy the kwargs to not mutate the shared pytest Mark object. It allows for token
        # to be persisted across test retries.
        snap_kwargs = dict(snap.kwargs)
        token = snap_kwargs.pop("token", None)
        if not token:
            token = request_token(request).replace(" ", "_").replace(os.path.sep, "_")

        snap_kwargs["subprocess_mode"] = request.node.get_closest_marker("subprocess") is not None
        with _snapshot_context(token, *snap.args, **snap_kwargs) as snapshot:
            try:
                yield snapshot
            finally:
                report = getattr(request.node, "rep_call", None)
                snapshot.verify_on_exit = report is not None and report.passed
    else:
        yield


@pytest.fixture
def snapshot_context(request):
    """
    Fixture to provide a context manager for executing code within a ``tests.utils.snapshot_context``
    with a default ``token`` based on the test function/``pytest`` request.

    def test_case(snapshot_context):
        with snapshot_context():
            # my code
    """
    token = request_token(request)

    @contextlib.contextmanager
    def _snapshot(**kwargs):
        if "token" not in kwargs:
            kwargs["token"] = token
        with _snapshot_context(**kwargs) as snapshot:
            yield snapshot

    return _snapshot


def dump_code_to_file(code, file):
    file.write(code_to_pyc(code, time.time(), len(code.co_code)))
    file.flush()


def unwind_params(params):
    if params is None:
        yield None
        return

    for _ in product(*([(k, v) for v in vs] for k, vs in params.items())):
        yield dict(_)


class FunctionDefFinder(ast.NodeVisitor):
    def __init__(self, func_name):
        super().__init__()
        self.func_name = func_name
        self._body = None

    def generic_visit(self, node):
        return self._body or super().generic_visit(node)

    def visit_FunctionDef(self, node):
        if node.name == self.func_name:
            self._body = node.body

    def find(self, file):
        if not (path := Path(file)).exists():
            if path.is_absolute() or not (path := Path(__file__).parents[1] / file).exists():
                raise FileNotFoundError(f"File {file} does not exist")

        t = ast.parse(path.read_text())
        self.visit(t)
        if self._body is None:
            raise ValueError(f"No synchronous subprocess scenario named {self.func_name} in {file}")
        wrapper = ast.parse(
            "try:\n"
            "    pass\n"
            "except BaseException as error:\n"
            "    import sys, unittest, pytest\n"
            "    if isinstance(error, (unittest.SkipTest, pytest.skip.Exception)):\n"
            "        sys.stdout.write(str(error))\n"
            "        raise SystemExit(77)\n"
            "    if isinstance(error, pytest.xfail.Exception):\n"
            "        sys.stdout.write(str(error))\n"
            "        raise SystemExit(78)\n"
            "    raise\n"
        )
        wrapper.body[0].body = self._body
        t.body = wrapper.body
        return ast.fix_missing_locations(t)


def is_stream_ok(
    stream: Optional[Union[bytes, str]],
    expected: Optional[Union[bytes, str, Callable[[Union[str, bytes, None]], bool]]],
):
    if expected is None:
        return True

    stream_str = stream.decode("utf-8") if isinstance(stream, bytes) else stream

    if callable(expected):
        return expected(stream_str)

    expected_str = expected.decode("utf-8") if isinstance(expected, bytes) else expected

    return stream_str == expected_str


def run_function_from_file(item, params=None):
    marker = item.get_closest_marker("subprocess")

    args = [sys.executable]

    timeout = marker.kwargs.get("timeout", DEFAULT_TIMEOUT)
    check_logs = marker.kwargs.get("check_logs", True)

    # Add ddtrace-run prefix in ddtrace-run mode
    if marker.kwargs.get("ddtrace_run", False):
        args.insert(0, DDTRACE_RUN)

    # Override environment variables for the subprocess
    env = os.environ.copy()
    pythonpath = os.getenv("PYTHONPATH", None)
    base_path = os.path.dirname(os.path.dirname(__file__))
    env["PYTHONPATH"] = os.pathsep.join((base_path, pythonpath)) if pythonpath is not None else base_path

    for key, value in marker.kwargs.get("env", {}).items():
        if value is None:  # None means remove the variable
            env.pop(key, None)
        else:
            env[key] = value

    if params is not None:
        env.update(params)

    expected_status = marker.kwargs.get("status", 0)
    expected_out = marker.kwargs.get("out", "")
    expected_err = marker.kwargs.get("err", "")

    with contextlib.ExitStack() as stack:
        cwd = None
        if isinstance(item, ClassSubprocessItem):
            args.extend(["-c", f"from tests.subprocesstest import run_scenario; run_scenario(*{item.method_spec!r})"])
        else:
            # Keep the service-name directory stable inside a unique parent for parallel workers.
            temp_dir = stack.enter_context(TemporaryDirectory())
            custom_temp_dir = os.path.join(temp_dir, DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME)
            os.makedirs(custom_temp_dir)
            with NamedTemporaryFile(mode="wb", suffix=".pyc", dir=custom_temp_dir, delete=False) as fp:
                file = Path(item.location[0])
                scenario = FunctionDefFinder(item.originalname).find(file)
                # Keep test assertions active while imported application code retains its optimization level.
                dump_code_to_file(compile(scenario, file, "exec", optimize=0), fp.file)
                if marker.kwargs.get("run_module", False):
                    cwd, module = split(splitext(fp.name)[0])
                    args.extend(["-m", module])
                else:
                    args.append(fp.name)

        args.extend(marker.kwargs.get("args", []))
        out: Union[bytes, str]
        err: Union[bytes, str]
        result = run_process(*args, env=env, cwd=cwd, timeout=timeout)
        out, err, status, _ = result
        check_scenario_outcome(ProcessResult(*result))

        if callable(expected_status):
            status_ok = expected_status(status)
        elif isinstance(expected_status, (set, tuple, list)):
            status_ok = status in expected_status
        else:
            status_ok = status == expected_status
        if not status_ok:
            raise AssertionError(
                "Expected status %s, got %s."
                "\n=== Captured STDOUT ===\n%r=== End of captured STDOUT ==="
                "\n=== Captured STDERR ===\n%r=== End of captured STDERR ===" % (expected_status, status, out, err)
            )

        if not is_stream_ok(out, expected_out):
            if check_logs:
                raise AssertionError("STDOUT: Expected [%r] got [%r]" % (expected_out, out))
            else:
                pytest.xfail("STDOUT: Expected [%r] got [%r]" % (expected_out, out))

        if not is_stream_ok(err, expected_err):
            if check_logs:
                raise AssertionError("STDERR: Expected [%r] got [%r]" % (expected_err, err))
            else:
                pytest.xfail("STDOUT: Expected [%r] got [%r]" % (expected_out, out))


class ClassSubprocessItem(pytest.Function):
    """Keep reporting metadata in pytest and execute only the method's lifecycle in a child."""

    def __init__(self, *args, original, params, **kwargs):
        callobj = original.obj
        if issubclass(original.cls, TestCase) and getattr(callobj, "__self__", None) is None:
            callobj = getattr(original.cls(original.originalname), original.originalname)
        super().__init__(
            *args,
            callobj=callobj,
            originalname=kwargs["name"] if params and not hasattr(original, "callspec") else original.originalname,
            callspec=getattr(original, "callspec", None),
            keywords=original.keywords,
            **kwargs,
        )
        self.originalname = original.originalname
        self.method_spec = (self.cls.__module__, self.cls.__qualname__, self.originalname)
        self.params = params
        self.own_markers = original.own_markers.copy()
        self.extra_keyword_matches.update(original.extra_keyword_matches)

    def setup(self):
        # Match the normal test environment without running the parent git-metadata fixture.
        # Remove the variable before explicit fixtures run, because some of them build packages
        # whose metadata records the repository URL.
        os.environ.pop("DD_GIT_REPOSITORY_URL", None)
        # Request only explicit dependencies, without Function.setup's autouse fixture setup.
        fixtures = dict.fromkeys(name for mark in self.iter_markers("usefixtures") for name in mark.args)
        for name in fixtures:
            self._request.getfixturevalue(name)
        if self.get_closest_marker("snapshot") is not None:
            self._request.getfixturevalue("snapshot")

    def runtest(self):
        run_function_from_file(self, params=self.params)


@pytest.hookimpl(trylast=True)
def pytest_collectstart(collector):
    if not isinstance(collector, pytest.Class):
        return
    original_collect = collector.collect

    def collect():
        for item in original_collect():
            if not isinstance(item, pytest.Function):
                yield item
                continue
            marker = item.get_closest_marker("subprocess")
            if marker is None:
                yield item
                continue
            if getfuncargnames(getattr(item.cls, item.originalname), cls=item.cls):
                raise collector.CollectError(
                    f"{item.nodeid}: subprocess methods cannot receive parent fixtures; "
                    "create child state in setup or use an explicit python_process test"
                )
            if hasattr(item, "callspec"):
                names = marker.kwargs.get("parametrize", {})
                variants = [{name: item.callspec.params[name] for name in names}]
            else:
                variants = unwind_params(marker.kwargs.get("parametrize"))
            for params in variants:
                suffix = ""
                if params and not hasattr(item, "callspec"):
                    suffix = "[" + "-".join(str(value) for value in params.values()) + "]"
                yield ClassSubprocessItem.from_parent(
                    item.parent,
                    name=item.name + suffix,
                    original=item,
                    params=params,
                )

    collector.collect = collect


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(session, config, items):
    """
    Don't let ITR skip tests that use markers that require execution in dd-trace-py's CI.

    Subprocess coverage collection is broken, and snapshot tests must run to validate test-agent output.

    Also: add py39 - py314 suffix as parametrization in test names
    """
    # All pytest-benchmark releases available at the time of writing (up to 5.3.0) read
    # Node._nodeid, which pytest 9.2 removed, so tests requesting the benchmark fixture
    # fail at fixture setup. This does not cover tests that exercise pytest-benchmark
    # inside nested pytest sessions: those carry their own skipif markers (see
    # tests/testing/internal/pytest/test_pytest_benchmark.py). Remove once pytest-benchmark
    # supports pytest >= 9.2.
    skip_benchmark = None
    if parse_version(pytest.__version__) >= (9, 2, 0):
        try:
            import pytest_benchmark  # noqa: F401
        except ImportError:
            pass
        else:
            skip_benchmark = pytest.mark.skip(reason="pytest-benchmark does not support pytest 9.2 or newer yet")

    py_tag = f"py{sys.version_info.major}.{sys.version_info.minor}"
    for item in items:
        snapshot_options = getattr(getattr(item, "obj", None), "_snapshot_options", None)
        if (
            snapshot_options is not None
            and not isinstance(item, ClassSubprocessItem)
            and item.get_closest_marker("subprocess") is not None
            and item.get_closest_marker("snapshot") is None
        ):
            # Extraction bypasses decorators; class methods execute theirs in the child.
            item.add_marker(pytest.mark.snapshot(**snapshot_options))
        if skip_benchmark is not None and "benchmark" in getattr(item, "fixturenames", ()):
            item.add_marker(skip_benchmark)
        if any(
            item.get_closest_marker(marker_name) for marker_name in ITR_UNSKIPPABLE_DDTRACE_MARKERS
        ) or "python_process" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.skipif(False, reason=ITR_UNSKIPPABLE_REASON))

        # Store original name and nodeid before modification
        if StashKey:
            # pytest >= 7.1.0: use stash
            item.stash[original_test_name_key] = item.name
            item.stash[original_test_nodeid_key] = item.nodeid
        else:
            # pytest < 7.1.0: use attributes
            setattr(item, original_test_name_key, item.name)
            setattr(item, original_test_nodeid_key, item.nodeid)

        name_base = item.name
        nodeid_base = item.nodeid

        suffixed_nodeid = f"{nodeid_base}[{py_tag}]"
        if NodeId is not None:
            # pytest >= 9.2 derives Node.nodeid from the structured Node._id, so assigning
            # Node._nodeid no longer has any effect.
            item._id = NodeId.parse(suffixed_nodeid)
        else:
            item._nodeid = suffixed_nodeid

        cls = getattr(item, "cls", None)
        is_unittest = isinstance(cls, type) and issubclass(cls, TestCase)
        if not is_unittest:
            item.name = f"{name_base}[{py_tag}]"


def pytest_generate_tests(metafunc):
    marker = metafunc.definition.get_closest_marker("subprocess")
    if marker:
        param_dict = marker.kwargs.get("parametrize", {})
        # Pretend the env parameters are fixtures, so pytest won't complain that they are not used by the function.
        metafunc.fixturenames.extend(param_dict.keys())

        for param_name, values in param_dict.items():
            metafunc.parametrize(param_name, values)


def pytest_pyfunc_call(pyfuncitem):
    marker = pyfuncitem.get_closest_marker("subprocess")
    if marker:
        param_dict = {
            name: pyfuncitem.callspec.params[name]
            for name in marker.kwargs.get("parametrize", {})
            if name in pyfuncitem.callspec.params
        }
        run_function_from_file(pyfuncitem, params=param_dict)
        return True  # Prevent regular test call


def _run(cmd):
    return subprocess.check_output(cmd, shell=True)


@contextlib.contextmanager
def create_package(directory, pyproject, setup):
    package_dir = os.path.join(directory, "mypackage")
    os.mkdir(package_dir)

    pyproject_file = os.path.join(package_dir, "pyproject.toml")
    with open(pyproject_file, "wb") as f:
        f.write(pyproject.encode("utf-8"))

    setup_file = os.path.join(package_dir, "setup.py")
    with open(setup_file, "wb") as f:
        f.write(setup.encode("utf-8"))

    _ = os.path.join(package_dir, "mypackage")
    os.mkdir(_)
    with open(os.path.join(_, "__init__.py"), "wb") as f:
        f.write(b'"0.0.1"')

    cwd = os.getcwd()
    os.chdir(package_dir)

    try:
        _run("git init")
        _run("git config --local user.name user")
        _run("git config --local user.email user@company.com")
        _run("git add .")
        _run("git commit --no-gpg-sign -m init")
        _run("git remote add origin https://username:password@github.com/companydotcom/repo.git")

        yield package_dir
    finally:
        os.chdir(cwd)


@pytest.fixture
def mypackage_example(tmpdir):
    with create_package(
        str(tmpdir),
        """\
[build-system]
requires = ["setuptools", "ddtrace"]
build-backend = "setuptools.build_meta"
""",
        """\
import ddtrace.sourcecode.setuptools_auto
from setuptools import setup

setup(
    name="mypackage",
    version="0.0.1",
)
""",
    ) as package:
        yield package


@pytest.fixture
def git_repo_empty(tmpdir):
    yield utils.git_repo_empty(tmpdir)


@pytest.fixture
def git_repo(git_repo_empty):
    yield utils.git_repo(git_repo_empty)


def _stop_remote_config_worker():
    if remoteconfig_poller.status == ServiceStatus.RUNNING:
        remoteconfig_poller.stop(join=True)
        remoteconfig_poller._worker = None


@pytest.fixture
def remote_config_worker():
    try:
        remoteconfig_poller.disable(join=True)
    except ServiceStatusError:
        pass
    remoteconfig_poller._client = RemoteConfigClient()
    try:
        yield
    finally:
        _stop_remote_config_worker()

    # Check remote config poller and Subscriber threads stop correctly
    # we have 2 threads: main thread and telemetry thread. TODO: verify if that alive thread is a bug
    # TODO: this assert doesn't work in CI, threading.active_count() > 50
    # assert threading.active_count() == 2


class SyncRemoteConfigPoller(RemoteConfigPoller):
    """RemoteConfigPoller subclass with testing utilities.

    This subclass adds a `poll()` method that forces the client's
    subscriber to poll new data, allowing synchronous testing without
    waiting for the periodic thread.
    """

    def poll(self) -> None:
        """Force client subscriber to poll new data for testing."""
        # A bare tick, which must not pass for an empty snapshot.
        self._client.dispatch_native_changes(None)


@pytest.fixture
def rc_poller():
    """Provide a SyncRemoteConfigPoller instance for testing.

    This creates an isolated poller instance that can be used synchronously
    in tests without relying on the global singleton.
    """
    poller = SyncRemoteConfigPoller()
    try:
        yield poller
    finally:
        # Clean up: stop any running services and reset state
        if poller.status == ServiceStatus.RUNNING:
            poller.disable(join=True)


@pytest.fixture
def telemetry_writer():
    # Since the only difference between regular and agentless behavior are the client's URL and endpoints, and the API
    # key header, we only test the telemetry submission to the agent, so this fixture is forced to not be agentless.
    telemetry_writer = TelemetryWriter(agentless=False)
    telemetry_writer.enable()

    # Capture emitted logs in-process, exposed as ``_logs``, so tests can assert on them: the native
    # worker otherwise only ships logs to the agent (there is no in-process buffer anymore). Wrapping
    # ``add_log`` is enough because ``add_error_log`` (used by the ddtrace error-log handler for IAST
    # native exceptions) funnels through it. Each entry mirrors the old ``LogData`` shape enough for
    # existing assertions (which key on ``message``).
    telemetry_writer._logs = []
    _orig_add_log = telemetry_writer.add_log

    def _capturing_add_log(level, message, stack_trace="", tags=None):
        telemetry_writer._logs.append(
            {"message": message, "level": getattr(level, "value", level), "stack_trace": stack_trace, "tags": tags}
        )
        return _orig_add_log(level, message, stack_trace=stack_trace, tags=tags)

    telemetry_writer.add_log = _capturing_add_log

    # main telemetry_writer must be disabled to avoid conflicts with the test telemetry_writer
    try:
        ddtrace.internal.telemetry.telemetry_writer.disable()
        with mock.patch("ddtrace.internal.telemetry.telemetry_writer", telemetry_writer):
            yield telemetry_writer

    finally:
        if telemetry_writer._worker is not None:
            telemetry_writer.disable()
        ddtrace.internal.telemetry.telemetry_writer = TelemetryWriter(agentless=False)


class TelemetryTestSession(utils.TestAgentClient):
    def __init__(self, token, telemetry_writer) -> None:
        self.token = token
        self.telemetry_writer = telemetry_writer
        super().__init__(agent_config.trace_agent_url, token)

    def clear(self):
        status, _ = self._request("GET", self._url("/test/session/clear"), retry=False)
        if status != 200:
            pytest.fail("Failed to clear session: %s" % self.token)
        return True

    def get_requests(self, filter_heartbeats=True):
        """Get a list of the requests sent to the test agent

        Results are in reverse order by ``seq_id``
        """
        status, body = self._request("GET", self._url("/test/session/requests"))

        if status != 200:
            pytest.fail("Failed to fetch session requests: %s %s %s" % (self.create_connection(), status, self.token))
        requests = []
        for req in json.loads(body.decode("utf-8")):
            if "api/v2/apmtelemetry" not in req["url"]:
                # /test/session/requests captures non telemetry payloads, ignore these requests
                continue
            req["body"] = json.loads(base64.b64decode(req["body"]))

            if req["body"]["request_type"] == "app-heartbeat" and filter_heartbeats:
                continue
            requests.append(req)

        return sorted(requests, key=lambda r: r["body"]["seq_id"], reverse=True)

    def get_events(self, event_type=None, filter_heartbeats=True):
        """Get a list of the event payloads sent to the test agent

        Results are in reverse order by ``seq_id``
        """
        requests = self.get_requests(filter_heartbeats=filter_heartbeats)
        events = []
        for req in requests:
            for req_body in self._get_request_bodies(req):
                if filter_heartbeats and req_body["request_type"] == "app-heartbeat":
                    # filter heartbeat events to reduce noise
                    continue
                if event_type is None or req_body["request_type"] == event_type:
                    events.append(req_body)
        return events

    def _get_request_bodies(self, req: dict[str, Any]) -> list[dict[str, Any]]:
        if req["body"]["request_type"] == "message-batch":
            payloads = req["body"]["payload"]
        else:
            payloads = [{"payload": req["body"].get("payload"), "request_type": req["body"]["request_type"]}]

        requests = []
        for payload in payloads:
            req_body = copy.deepcopy(req["body"])
            req_body["request_type"] = payload["request_type"]
            req_body["payload"] = payload.get("payload") or {}
            requests.append(req_body)
        return requests

    def get_metrics(self, name=None):
        metrics = []
        for event in self.get_events("generate-metrics"):
            for series in event["payload"]["series"]:
                if name is None or series["metric"] == name:
                    metrics.append(series)
        metrics.sort(key=lambda x: (x["metric"], x["tags"]))
        return metrics

    def get_dependencies(self, name=None):
        deps = []
        for event in self.get_events("app-dependencies-loaded"):
            for dep in event["payload"]["dependencies"]:
                if name is None or dep["name"] == name:
                    deps.append(dep)
        deps.sort(key=lambda x: x["name"])
        return deps

    def get_configurations(self, name=None, ignores=None, remove_seq_id=False, effective=False):
        ignores = ignores or []
        configurations = []
        events_with_configs = self.get_events("app-started") + self.get_events("app-client-configuration-change")
        for event in events_with_configs:
            for config in event["payload"]["configuration"]:
                if config["name"] == name or (name is None and config["name"] not in ignores):
                    configurations.append(config)

        configurations.sort(key=lambda x: x["seq_id"])
        if effective:
            config_map = {}
            for c in configurations:
                config_map[c["name"]] = c
            configurations = list(config_map.values())

        if remove_seq_id:
            for c in configurations:
                c.pop("seq_id")

        # The native worker always emits a per-config ``config_id`` - noise for the test.
        for c in configurations:
            if c.get("config_id") is None:
                c.pop("config_id", None)

        return configurations


@pytest.fixture
def test_agent_session(telemetry_writer: TelemetryWriter, request: Any) -> Generator[TelemetryTestSession, None, None]:
    token = request_token(request) + "".join(random.choices("abcdefghijklmnopqrstuvwxyz", k=32))
    requests = TelemetryTestSession(token, telemetry_writer)

    status, body = requests._request("GET", requests._url("/test/session/start"), retry=False)
    if status != 200:
        pytest.fail(body.decode("utf-8", errors="replace"), pytrace=False)

    # Apply the token AFTER the session is registered: the native worker is rebuilt
    # and (re-)emits app-started, which must land in this session to be asserted on.
    telemetry_writer._restart_sequence()
    telemetry_writer.set_test_session_token(token)
    # Export the session token for child processes via the canonical carrier the trace
    # writer, Remote Config, and the telemetry worker all read (an
    # X-Datadog-Test-Session-Token pair in _DD_TRACE_WRITER_ADDITIONAL_HEADERS), merging
    # into any headers already set rather than clobbering them.
    persistent_headers = os.environ.get("_DD_TRACE_WRITER_ADDITIONAL_HEADERS")
    headers = parse_tags_str(persistent_headers or "")
    headers["X-Datadog-Test-Session-Token"] = token
    os.environ["_DD_TRACE_WRITER_ADDITIONAL_HEADERS"] = ",".join("%s:%s" % (k, v) for k, v in headers.items())

    p_agentless = os.environ.get("DD_CIVISIBILITY_AGENTLESS_ENABLED", "")
    try:
        # The default environment for the telemetry writer tests disables agentless mode
        # because the behavior is identical except for the trace URL, endpoint, and
        # presence of an API key header.
        os.environ["DD_CIVISIBILITY_AGENTLESS_ENABLED"] = "0"
        yield requests
    finally:
        os.environ["DD_CIVISIBILITY_AGENTLESS_ENABLED"] = p_agentless
        if persistent_headers is None:
            os.environ.pop("_DD_TRACE_WRITER_ADDITIONAL_HEADERS", None)
        else:
            os.environ["_DD_TRACE_WRITER_ADDITIONAL_HEADERS"] = persistent_headers


@pytest.fixture()
def caplog(caplog):
    """
    During tests, ddtrace logs are not propagated to the root logger by default (see PR #14121).
    This breaks caplog tests that capture logs from the ddtrace logger, so we need to re-enable propagation for those.
    """
    ddtrace_logger = logging.getLogger("ddtrace")

    try:
        original_propagate = ddtrace_logger.propagate
        ddtrace_logger.propagate = True
        ddtrace_logger.setLevel(logging.NOTSET)
        yield caplog

    finally:
        ddtrace_logger.propagate = original_propagate
