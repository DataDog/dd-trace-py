import os
import shutil
import sys
import warnings

import pytest

import tests.crashtracker.utils as utils


# Crashtracking tests intentionally fork after initializing ddtrace, which spawns worker
# threads; Python 3.12 now emits a DeprecationWarning for that sequence, so ignore it to
# keep stderr assertions stable (mirrors telemetry tests)
warnings.filterwarnings("ignore", category=DeprecationWarning)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_available():
    from ddtrace.internal.core import crashtracking

    assert crashtracking.is_available


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_config():
    import pytest

    from tests.crashtracker.utils import CrashtrackerWrapper

    ct = CrashtrackerWrapper(1234, "config")
    assert ct.start()
    stdout_msg, stderr_msg = ct.logs()
    if stdout_msg or stderr_msg:
        pytest.fail("contents of stdout.log: %s, stderr.log: %s" % (stdout_msg, stderr_msg))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_config_bytes():
    import os

    import pytest

    from ddtrace.internal.core import crashtracking
    from ddtrace.internal.settings.crashtracker import config as crashtracker_config
    from tests.crashtracker.utils import read_files

    # Delete the stdout and stderr files if they exist
    base_name = b"config_bytes"
    stdout, stderr = (f"{base_name}.{x}.log" for x in (b"stdout", b"stderr"))
    for file in [stdout, stderr]:
        if os.path.exists(file):
            os.unlink(file)

    try:
        crashtracker_config.debug_url = "http://localhost:1234"
        crashtracker_config.stdout_filename = stdout
        crashtracker_config.stderr_filename = stderr
        crashtracker_config.resolve_frames = "full"

        tags = {
            "service": b"my_favorite_service",
            "version": b"v0.0.0.0.0.0.1",
            "runtime": b"shmython",
            "runtime_version": b"v9001",
            "runtime_id": b"0",
            "library_version": b"v2.7.1.8",
        }

        crashtracking.start(tags)
    except Exception:
        pytest.fail("Exception when starting crashtracker")

    stdout_msg, stderr_msg = read_files([stdout, stderr])
    if stdout_msg or stderr_msg:
        pytest.fail("contents of stdout.log: %s, stderr.log: %s" % (stdout_msg, stderr_msg))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_started():
    import pytest

    from ddtrace.internal.core import crashtracking
    from tests.crashtracker.utils import CrashtrackerWrapper

    try:
        ct = CrashtrackerWrapper(1234, "started")
        assert ct.start()
        assert crashtracking.is_started()  # Confirmation at the module level
    except Exception:
        pytest.fail("Exception when starting crashtracker")

    stdout_msg, stderr_msg = ct.logs()
    if stdout_msg or stderr_msg:
        pytest.fail("contents of stdout.log: %s, stderr.log: %s" % (stdout_msg, stderr_msg))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_receiver_not_in_path():
    import os
    import shutil

    import pytest

    from ddtrace.internal.core import crashtracking
    from tests.crashtracker.utils import CrashtrackerWrapper

    try:
        # Remove the receiver from the path. This mimics the case where we don't
        # have _dd_crashtracker_receiver in the PATH, for example when running
        # in an injected environment. And we should just load the script
        # directly.
        os.environ["PATH"] = ""
        dd_crashtracker_receiver = shutil.which("_dd_crashtracker_receiver")
        assert dd_crashtracker_receiver is None

        ct = CrashtrackerWrapper(1234, "started")
        assert ct.start()
        assert crashtracking.is_started()  # Confirmation at the module level
    except Exception:
        pytest.fail("Exception when starting crashtracker")

    stdout_msg, stderr_msg = ct.logs()
    if stdout_msg or stderr_msg:
        pytest.fail("contents of stdout.log: %s, stderr.log: %s" % (stdout_msg, stderr_msg))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_simple():
    # This test does the following
    # 1. Finds a random port in the range 10000-20000 it can bind to (5 retries)
    # 2. Listens on that port for new connections
    # 3. Starts the crashtracker with the URL set to the port
    # 4. Crashes the process
    # 5. Verifies that the crashtracker sends a crash ping to the server
    # 6. Verifies that the crashtracker sends a crash report to the server
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    import ctypes
    import os

    import tests.crashtracker.utils as utils

    with utils.with_test_agent() as client:
        ct = utils.CrashtrackerWrapper(base_name="simple")

        # Fork happens after ddtrace started threads; see warning suppression note above.
        pid = os.fork()
        if pid == 0:
            assert ct.start()
            stdout_msg, stderr_msg = ct.logs()
            assert not stdout_msg, stdout_msg
            assert not stderr_msg, stderr_msg

            utils.disable_core_dumps()
            ctypes.string_at(0)
            sys.exit(-1)

        # Part 5, Check for the crash ping
        _ping = utils.get_crash_ping(client, service=ct.service)

        # Part 6, Check to see if the listening socket was triggered, if so accept the connection
        # then check to see if the resulting connection is readable
        report = utils.get_crash_report(client, service=ct.service)
        # The crash came from string_at.  Since the over-the-wire format is multipart, chunked HTTP,
        # just check for the presence of the raw string 'string_at' in the response.
        assert b"string_at" in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_simple_fork():
    # This is similar to the simple test, except crashtracker initialization is done
    # in the parent
    import ctypes
    import os
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    import tests.crashtracker.utils as utils

    # Part 1 and 2
    with utils.with_test_agent() as client:
        # Part 3, setup crashtracker in parent
        ct = utils.CrashtrackerWrapper(base_name="simple_fork")
        assert ct.start()
        stdout_msg, stderr_msg = ct.logs()
        assert not stdout_msg
        assert not stderr_msg

        # Part 4, Fork and crash
        # Fork happens after ddtrace started threads; see warning suppression note above.
        pid = os.fork()
        if pid == 0:
            utils.disable_core_dumps()
            ctypes.string_at(0)
            sys.exit(-1)  # just in case

        # Part 5, check for crash ping
        _ping = utils.get_crash_ping(client, service=ct.service)

        # Part 6, check for crash report
        report = utils.get_crash_report(client, service=ct.service)
        assert b"string_at" in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_simple_sigbus():
    # This is similar to the simple fork test, except instead of raising a SIGSEGV,
    # it organically raises a real SIGBUS.
    import ctypes
    from ctypes.util import find_library
    import os
    import tempfile
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    import tests.crashtracker.utils as utils

    # Part 0, set up the interface to mmap.  We don't want to use mmap.mmap because it has too much protection.
    libc = ctypes.CDLL(find_library("c"))
    assert libc
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
    libc.mmap.restype = ctypes.c_void_p
    PROT_WRITE = ctypes.c_int(0x2)  # Maybe there's a better way to get this constant?
    MAP_PRIVATE = ctypes.c_int(0x02)

    with utils.with_test_agent() as client:
        # Part 3, setup crashtracker in parent
        ct = utils.CrashtrackerWrapper(base_name="simple_sigbus")
        assert ct.start()
        stdout_msg, stderr_msg = ct.logs()
        assert not stdout_msg, stdout_msg
        assert not stderr_msg, stderr_msg

        # Part 4, Fork and crash
        # Fork happens after ddtrace started threads; see warning suppression note above.
        pid = os.fork()
        if pid == 0:
            utils.disable_core_dumps()
            with tempfile.TemporaryFile() as tmp_file:
                tmp_file.write(b"aaaaaa")  # write some data to the file
                fd = tmp_file.fileno()  # get the file descriptor
                mm = libc.mmap(
                    ctypes.c_void_p(0),
                    ctypes.c_size_t(4096),
                    PROT_WRITE,
                    MAP_PRIVATE,
                    ctypes.c_int(fd),
                    ctypes.c_long(0),
                )
                assert mm
                assert mm != ctypes.c_void_p(-1).value
                arr_type = ctypes.POINTER(ctypes.c_char * 4096)
                arr = ctypes.cast(mm, arr_type).contents
                arr[4095] = b"x"  # sigbus
            sys.exit(-1)  # just in case

        # Part 5, check for crash ping
        _ping = utils.get_crash_ping(client, service=ct.service)

        # Part 6, check for crash report
        report = utils.get_crash_report(client, service=ct.service)
        assert report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_raise_sigsegv():
    import os
    import signal
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    import tests.crashtracker.utils as utils

    with utils.with_test_agent() as client:
        ct = utils.CrashtrackerWrapper(base_name="raise_sigsegv")
        assert ct.start()
        stdout_msg, stderr_msg = ct.logs()
        assert not stdout_msg
        assert not stderr_msg

        # Part 4, raise SIGSEGV
        # Fork happens after ddtrace started threads; see warning suppression note above.
        pid = os.fork()
        if pid == 0:
            utils.disable_core_dumps()
            os.kill(os.getpid(), signal.SIGSEGV.value)
            sys.exit(-1)

        # Part 5, check for crash ping
        _ping = utils.get_crash_ping(client, service=ct.service)

        # Part 6, check for crash report
        report = utils.get_crash_report(client, service=ct.service)
        assert b"os_kill" in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_raise_sigbus():
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    import os
    import signal

    import tests.crashtracker.utils as utils

    with utils.with_test_agent() as client:
        ct = utils.CrashtrackerWrapper(base_name="raise_sigbus")
        assert ct.start()
        stdout_msg, stderr_msg = ct.logs()
        assert not stdout_msg
        assert not stderr_msg

        # Part 4, raise SIGBUS
        # Fork happens after ddtrace started threads; see warning suppression note above.
        pid = os.fork()
        if pid == 0:
            utils.disable_core_dumps()
            os.kill(os.getpid(), signal.SIGBUS.value)
            sys.exit(-1)

        # Part 5, check for crash ping
        _ping = utils.get_crash_ping(client, service=ct.service)

        # Part 6, check for crash report
        report = utils.get_crash_report(client, service=ct.service)
        assert b"os_kill" in report["body"]


preload_code = """
import warnings
# This test logs the following warning in py3.12:
# This process (pid=402) is multi-threaded, use of fork() may lead to deadlocks in the child
warnings.filterwarnings("ignore", category=DeprecationWarning)

import ctypes
import resource
import sys
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # crashing on purpose, no core dump
ctypes.string_at(0)
sys.exit(-1)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_preload_default(ddtrace_run_python_code_in_subprocess):
    # Call the program
    service = "test_crashtracker_preload_default"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        stdout, stderr, exitcode, _ = ddtrace_run_python_code_in_subprocess(preload_code, env=env)

        # Check for expected exit condition
        assert not stdout
        assert not stderr
        assert exitcode == -11  # exit code for SIGSEGV

        # Part 5, check for crash ping
        _ping = utils.get_crash_ping(client, service=service)

        # Part 6, check for crash report
        report = utils.get_crash_report(client, service=service)
        assert b"string_at" in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_preload_disabled(ddtrace_run_python_code_in_subprocess):
    # Call the program
    service = "test_crashtracker_preload_disabled"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        env["DD_CRASHTRACKING_ENABLED"] = "false"
        stdout, stderr, exitcode, _ = ddtrace_run_python_code_in_subprocess(preload_code, env=env)

        # Check for expected exit condition
        assert not stdout
        assert not stderr
        assert exitcode == -11

        # No crash reports should be sent. Since other tests might be sending reports
        # to the same agent, we check that no report with our service name was sent.
        assert not any(service.encode() in msg["body"] for msg in client.crash_messages())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess(env={"DD_CRASHTRACKING_ENABLED": "true"})
def test_crashtracker_preload_starts_before_products() -> None:
    # A native crash during the startup of a product is reported only if the
    # crashtracker is already running.
    from ddtrace.internal.core import crashtracking
    from ddtrace.internal.products import manager

    started_before_products: list[bool] = []
    manager.run_protocol = lambda: started_before_products.append(crashtracking.is_started())

    import ddtrace.bootstrap.preload  # noqa: F401

    assert started_before_products == [True]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess(env={"DD_CRASHTRACKING_ENABLED": "true"}, err=None)
def test_crashtracker_preload_panic_does_not_block_products() -> None:
    from ddtrace.internal.core import crashtracking
    from ddtrace.internal.products import manager

    class PanicException(BaseException):
        pass

    # is_panic_exception matches on the module and class name of pyo3_runtime.PanicException.
    PanicException.__module__ = "pyo3_runtime"

    def crashtracker_init(*args: object, **kwargs: object) -> None:
        raise PanicException("crashtracker_init panicked")

    crashtracking.crashtracker_init = crashtracker_init

    run_protocol_calls: list[bool] = []
    manager.run_protocol = lambda: run_protocol_calls.append(True)

    import ddtrace.bootstrap.preload  # noqa: F401

    assert not crashtracking.is_started()
    assert run_protocol_calls == [True]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess(env={"DD_CRASHTRACKING_ENABLED": "true"}, err=None)
def test_crashtracker_start_failure_reinstalls_segv_handler() -> None:
    import sys
    import types

    from ddtrace.internal.core import crashtracking

    class PanicException(BaseException):
        pass

    # is_panic_exception matches on the module and class name of pyo3_runtime.PanicException.
    PanicException.__module__ = "pyo3_runtime"

    calls: list[str] = []
    stack_mod = types.ModuleType("_ddtrace_native.profiling.stack")
    stack_mod.uninstall_segv_handler = lambda: calls.append("uninstall")  # type: ignore[attr-defined]
    stack_mod.reinstall_segv_handler = lambda: calls.append("reinstall")  # type: ignore[attr-defined]
    sys.modules["_ddtrace_native.profiling.stack"] = stack_mod

    for exc_type in (RuntimeError, PanicException):

        def crashtracker_init(*args: object, **kwargs: object) -> None:
            raise exc_type("crashtracker_init failed")

        crashtracking.crashtracker_init = crashtracker_init
        calls.clear()

        assert crashtracking.start() is False
        assert calls == ["uninstall", "reinstall"], (exc_type, calls)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess(env={"DD_CRASHTRACKING_ENABLED": "true", "DD_PROFILING_ENABLED": "false"}, err=None)
def test_crashtracker_start_keeps_profiler_segv_handler_on_top() -> None:
    # The profiler's SIGSEGV handler recovers from the faults its stack sampler expects and passes the others on.
    # It must stay above the crashtracker's, even when profiling is off: importing the profiling settings loads the
    # native stack module, which installs the handler.
    import ctypes
    import os
    import sys

    from ddtrace.internal.core import crashtracking

    assert "_ddtrace_native.profiling.stack" in sys.modules
    stack_dir = os.path.dirname(os.path.realpath(sys.modules["_ddtrace_native.profiling.stack"].__file__))

    libc = ctypes.CDLL(None)

    class Sigaction(ctypes.Structure):
        # The handler is the first field of struct sigaction. The padding covers the rest on Linux.
        _fields_ = [("handler", ctypes.c_void_p), ("rest", ctypes.c_char * 256)]

    class DlInfo(ctypes.Structure):
        _fields_ = [
            ("fname", ctypes.c_char_p),
            ("fbase", ctypes.c_void_p),
            ("sname", ctypes.c_char_p),
            ("saddr", ctypes.c_void_p),
        ]

    def segv_handler_library() -> str:
        action = Sigaction()
        assert libc.sigaction(11, None, ctypes.byref(action)) == 0
        info = DlInfo()
        assert libc.dladdr(ctypes.c_void_p(action.handler), ctypes.byref(info)) != 0
        return os.path.realpath(info.fname.decode())

    assert os.path.dirname(segv_handler_library()) == stack_dir

    assert crashtracking.start()
    top = segv_handler_library()
    assert os.path.dirname(top) == stack_dir, top

    # The crashtracker restarts in the child.
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        os.write(write_fd, segv_handler_library().encode())
        os._exit(0)
    os.close(write_fd)
    os.waitpid(pid, 0)
    with os.fdopen(read_fd) as child:
        child_top = child.read()
    assert os.path.dirname(child_top) == stack_dir, child_top


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_start_propagates_base_exception() -> None:
    import pytest

    from ddtrace.internal.core import crashtracking

    def crashtracker_init(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt()

    crashtracking.crashtracker_init = crashtracker_init

    with pytest.raises(KeyboardInterrupt):
        crashtracking.start()


auto_code = """
import warnings
# This test logs the following warning in py3.12:
# This process (pid=402) is multi-threaded, use of fork() may lead to deadlocks in the child
warnings.filterwarnings("ignore", category=DeprecationWarning)

import ctypes
import ddtrace.auto
import resource
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # crashing on purpose, no core dump
ctypes.string_at(0)
sys.exit(-1)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_auto_default(run_python_code_in_subprocess):
    # Call the program
    service = "test_crashtracker_auto_default"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        stdout, stderr, exitcode, _ = run_python_code_in_subprocess(auto_code, env=env)

        # Check for expected exit condition
        assert not stdout
        assert not stderr
        assert exitcode == -11

        # Part 5, check for crash ping
        _ping = utils.get_crash_ping(client, service=service)

        # Part 6, check for crash report
        report = utils.get_crash_report(client, service=service)
        assert b"string_at" in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_auto_nostack(run_python_code_in_subprocess):
    import json

    # Call the program
    service = "test_crashtracker_auto_nostack"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        env["DD_CRASHTRACKING_STACKTRACE_RESOLVER"] = "none"
        stdout, stderr, exitcode, _ = run_python_code_in_subprocess(auto_code, env=env)

        # Check for expected exit condition
        assert not stdout
        assert not stderr
        # ctypes.string_at(0) typically produces SIGSEGV (-11) but can produce
        # SIGBUS (-7) on some kernel versions / memory configurations.
        assert exitcode in (-11, -7), f"Expected crash signal, got {exitcode}"

        # Check for crash ping
        _ping = utils.get_crash_ping(client, service=service)

        # Wait for the connection
        report = utils.get_crash_report(client, service=service)

        # Check that we don't have stack in error; we might still have it in runtime_stacks
        body = json.loads(report["body"])
        message = json.loads(body["payload"]["logs"][0]["message"])
        error = message["error"]
        assert "string_at" not in error


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_auto_disabled(run_python_code_in_subprocess):
    # Call the program
    service = "test_crashtracker_auto_disabled"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        env["DD_CRASHTRACKING_ENABLED"] = "false"
        stdout, stderr, exitcode, _ = run_python_code_in_subprocess(auto_code, env=env)

        # Check for expected exit condition
        assert not stdout
        assert not stderr
        assert exitcode == -11

        # No crash reports should be sent. Since other tests might be sending reports
        # to the same agent, we check that no report with our service name was sent.
        assert not any(service.encode() in msg["body"] for msg in client.crash_messages())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.skipif(sys.version_info < (3, 10), reason="Runtime stacks are only supported on CPython >= 3.10")
def test_crashtracker_runtime_stacktrace_required(run_python_code_in_subprocess):
    import json

    service = "test_crashtracker_runtime_stacktrace_required"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        stdout, stderr, exitcode, _ = run_python_code_in_subprocess(auto_code, env=env)

        # Check for expected exit condition
        assert not stdout
        assert not stderr
        assert exitcode == -11

        # Check for crash ping
        _ping = utils.get_crash_ping(client, service=service)

        # Check for crash report
        report = utils.get_crash_report(client, service=service)

        # We should get the experimental field because `string_at` is in both the
        # native frames stacktrace and experimental runtime_stacks field
        body = json.loads(report["body"])
        message = json.loads(body["payload"]["logs"][0]["message"])
        assert "string_at" in json.dumps(message["experimental"])


code_all_threads = """
import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning)

import ctypes
import sys
import threading
import time

import ddtrace.auto

_hold = threading.Event()

def _set_os_thread_name(name: str) -> None:
    # Crashtracker reads Linux task comm; set it explicitly (not only Thread.name).
    libc = ctypes.CDLL("libc.so.6")
    libc.pthread_self.restype = ctypes.c_void_p
    libc.pthread_setname_np.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    libc.pthread_setname_np.restype = ctypes.c_int
    libc.pthread_setname_np(libc.pthread_self(), name.encode("utf-8", "replace"))


def _worker(name: str) -> None:
    _set_os_thread_name(name)
    _hold.wait()

for i in range(3):
    threading.Thread(target=_worker, args=(f"test_thread_{i}",), daemon=False).start()

time.sleep(0.1)

import resource
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # crashing on purpose, no core dump
ctypes.string_at(0)
sys.exit(-1)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_all_threads(run_python_code_in_subprocess):
    service = "test_crashtracker_all_threads"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        stdout, stderr, exitcode, _ = run_python_code_in_subprocess(code_all_threads, env=env)

        assert not stdout
        assert not stderr
        assert exitcode == -11

        _ping = utils.get_crash_ping(client, service=service)

        report = utils.get_crash_report(client, service=service)

        assert b"test_thread_0" in report["body"]
        assert b"test_thread_1" in report["body"]
        assert b"test_thread_2" in report["body"]
        assert b"string_at" in report["body"]


# Tracing publishes the active span into the OTel thread-context slot on its own.
# Crash tracking reads that slot at crash time; this script does not write the record.
_otel_thread_context_crash_code = """
import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning)

import ctypes
import resource
import sys
import threading

import ddtrace.auto
from ddtrace.internal.settings._config import config
from ddtrace.trace import tracer

assert config._otel_thread_context_enabled, "DD_TRACE_OTEL_CTX_ENABLED did not enable thread context sharing"

NUM_WORKERS = 3
# Every worker plus the main thread must be inside its span before the crash.
all_traced = threading.Barrier(NUM_WORKERS + 1)
hold = threading.Event()


def _traced_child():
    with tracer.trace("otel-thread-context-child"):
        return 1


def _worker(index):
    with tracer.trace(f"otel-thread-context-worker-{index}"):
        assert _traced_child() == 1
        all_traced.wait(timeout=30)
        hold.wait()  # keep the span active until the process crashes


# Start the workers outside any span so each one traces its own root span rather than
# inheriting the main thread's active context.
for i in range(NUM_WORKERS):
    threading.Thread(target=_worker, args=(i,), daemon=True).start()

with tracer.trace("otel-thread-context-work"):
    assert _traced_child() == 1
    all_traced.wait(timeout=30)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # crashing on purpose, no core dump
    ctypes.string_at(0)

sys.exit(-1)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_otel_thread_context(run_python_code_in_subprocess):
    import json

    service = "test_crashtracker_otel_thread_context"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        env["DD_TRACE_OTEL_CTX_ENABLED"] = "true"
        stdout, stderr, exitcode, _ = run_python_code_in_subprocess(_otel_thread_context_crash_code, env=env)

        assert not stdout, stdout
        assert not stderr, stderr
        assert exitcode == -11, exitcode

        _ping = utils.get_crash_ping(client, service=service)

        report = utils.get_crash_report(client, service=service)
        assert b"string_at" in report["body"]
        body = json.loads(report["body"])
        message = json.loads(body["payload"]["logs"][0]["message"])
        contexts = message["experimental"]["otel_thread_contexts"]
        # 4 contexts: main thread, 3 workers
        assert len(contexts) == 4, message["experimental"]
        for context in contexts:
            assert context["span_id"] is not None
            assert context["trace_id"] is not None


# Subprocess code for test_crashtracker_native_extension_crash.
#
# Using C++ means the symbol is name-mangled in the binary
# (e.g. _ZN5crash9null_derefEv). The crashtracker must demangle it back to
# "crash::null_deref()"
_native_extension_crash_code = """
import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning)

import ctypes
import os
import subprocess
import sys
import tempfile

_cpp_source = '''
#include <cstdlib>
namespace crash {
    void null_deref() {
        volatile int* p = nullptr;
        *p = 0xDEAD;
    }
}
extern "C" void trigger_crash() { crash::null_deref(); }
'''

_tmpdir = tempfile.mkdtemp()
_src = os.path.join(_tmpdir, "crash_ext.cpp")
_so  = os.path.join(_tmpdir, "crash_ext.so")
with open(_src, "w") as _f:
    _f.write(_cpp_source)

_r = subprocess.run(["g++", "-shared", "-fPIC", "-o", _so, _src], capture_output=True)
if _r.returncode != 0:
    sys.exit(99)  # g++ not available or compilation failed

_lib = ctypes.CDLL(_so)
_lib.trigger_crash.restype  = None
_lib.trigger_crash.argtypes = []

import ddtrace.auto  # starts the crashtracker
import resource
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # crashing on purpose, no core dump
_lib.trigger_crash()
sys.exit(-1)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.skipif(not shutil.which("g++"), reason="g++ required to compile the native extension")
def test_crashtracker_native_extension_crash(run_python_code_in_subprocess):
    import json

    service = "test_crashtracker_native_extension_crash"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        stdout, stderr, exitcode, _ = run_python_code_in_subprocess(_native_extension_crash_code, env=env)

        assert not stdout
        assert not stderr
        assert exitcode == -11, f"Expected SIGSEGV (-11), got {exitcode}"

        _ping = utils.get_crash_ping(client)

        report = utils.get_crash_report(client)
        body = json.loads(report["body"])
        message = json.loads(body["payload"]["logs"][0]["message"])

        native_stack = json.dumps(message["error"]["stack"])

        assert "crash::null_deref" in native_stack, native_stack


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_user_tags_envvar(run_python_code_in_subprocess):
    # Call the program
    service = "test_crashtracker_user_tags_envvar"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service

        # Injecting tags, but since the way we validate them is with a raw-data string search, we make things unique
        tag_prefix = "cryptocrystalline"
        tags = {
            tag_prefix + "_tag1": "quartz_flint",
            tag_prefix + "_tag2": "quartz_chert",
        }
        env["DD_CRASHTRACKING_TAGS"] = ",".join(["%s:%s" % (k, v) for k, v in tags.items()])
        stdout, stderr, exitcode, _ = run_python_code_in_subprocess(auto_code, env=env)

        # Check for expected exit condition
        assert not stdout
        assert not stderr
        assert exitcode == -11

        # Check for crash ping
        _ping = utils.get_crash_ping(client, service=service)

        # Check for crash report
        report = utils.get_crash_report(client, service=service)

        # Now check for the tags
        for k, v in tags.items():
            assert k.encode() in report["body"]
            assert v.encode() in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_set_tag_profiler_config(snapshot_context, run_python_code_in_subprocess):
    from ddtrace.internal.settings.profiling import config as profiling_config
    from ddtrace.internal.settings.profiling import config_str

    service = "test_crashtracker_set_tag_profiler_config"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        env["DD_PROFILING_ENABLED"] = "1"
        stdout, stderr, exitcode, _ = run_python_code_in_subprocess(auto_code, env=env)

        assert not stdout
        assert not stderr
        assert exitcode == -11

        # Check for crash ping
        _ping = utils.get_crash_ping(client, service=service)

        # Check for crash report
        report = utils.get_crash_report(client, service=service)
        # Now check for the profiler_config tag
        assert b"profiler_config" in report["body"]

        profiler_config = config_str(profiling_config)
        assert profiler_config.encode() in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_user_tags_profiling():
    # Tests tag ingestion in the backend API (which is currently out of profiling)
    import ctypes
    import os
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    import tests.crashtracker.utils as utils

    # Define some tags
    tag_prefix = "manganese_oxides"
    tags = {
        tag_prefix + "_tag1": "pyrolusite",
        tag_prefix + "_tag2": "birnessite",
    }

    with utils.with_test_agent() as client:
        ct = utils.CrashtrackerWrapper(base_name="user_tags_profiling", tags=tags)

        # Fork happens after ddtrace started threads; see warning suppression note above.
        pid = os.fork()
        if pid == 0:
            assert ct.start()
            stdout_msg, stderr_msg = ct.logs()
            assert not stdout_msg
            assert not stderr_msg

            utils.disable_core_dumps()
            ctypes.string_at(0)
            sys.exit(-1)

        # Check for crash ping
        _ping = utils.get_crash_ping(client, service=ct.service)

        # Check for crash report
        report = utils.get_crash_report(client, service=ct.service)
        assert b"string_at" in report["body"]

        # Now check for the tags
        for k, v in tags.items():
            assert k.encode() in report["body"]
            assert v.encode() in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_user_tags_core():
    # Tests tag ingestion in the core API
    import ctypes
    import os
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    import tests.crashtracker.utils as utils

    # Define some tags
    tag_prefix = "manganese_oxides"
    tags = {
        tag_prefix + "_tag1": "pyrolusite",
        tag_prefix + "_tag2": "birnessite",
    }

    with utils.with_test_agent() as client:
        ct = utils.CrashtrackerWrapper(base_name="user_tags_core", tags=tags)

        # Fork happens after ddtrace started threads; see warning suppression note above.
        pid = os.fork()
        if pid == 0:
            assert ct.start()
            stdout_msg, stderr_msg = ct.logs()
            assert not stdout_msg
            assert not stderr_msg

            utils.disable_core_dumps()
            ctypes.string_at(0)
            sys.exit(-1)

        # Check for crash ping
        _ping = utils.get_crash_ping(client, service=ct.service)

        # Check for crash report
        report = utils.get_crash_report(client, service=ct.service)
        assert b"string_at" in report["body"]

        # Now check for the tags
        for k, v in tags.items():
            assert k.encode() in report["body"]
            assert v.encode() in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_process_tags():
    # Tests process_tag ingestion in the core API
    import ctypes
    import os
    import sys
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    import tests.crashtracker.utils as utils

    with utils.with_test_agent() as client:
        ct = utils.CrashtrackerWrapper(base_name="tags_required")

        # Fork happens after ddtrace started threads; see warning suppression note above.
        pid = os.fork()
        if pid == 0:
            assert ct.start()
            stdout_msg, stderr_msg = ct.logs()
            assert not stdout_msg
            assert not stderr_msg

            utils.disable_core_dumps()
            ctypes.string_at(0)
            sys.exit(-1)

        # Check for crash ping
        _ping = utils.get_crash_ping(client, service=ct.service)

        # Check for crash report
        report = utils.get_crash_report(client, service=ct.service)
        assert b"string_at" in report["body"]

        # Verify process_tags are present in crash report
        assert b"process_tags" in report["body"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess(err=None)
def test_crashtracker_echild_hang():
    """
    It's possible for user code and services to harvest child processes by doing a `waitpid()` until errno is ECHILD.
    Although this is a more common pattern for native code, because the crashtracking receiver could suppress this
    condition, we test for it.
    """
    import ctypes
    import os
    import random
    import sys
    import time
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    import tests.crashtracker.utils as utils

    # Create a port and listen on it
    with utils.with_test_agent():
        # We're going to create a lot of child processes and we're not going to care about whether they successfully
        # send crashtracking data.  Accordingly, we create a file--children will append here if they run into an
        # unwanted condition, and we'll check it at the end.
        err_file = "/tmp/echild_error.log"

        # Set this process as a subreaper, since we want deparented children to be visible to us
        # (this emulates the behavior of a service which is PID 1 in a container)
        utils.set_cerulean_mollusk()

        # Fork, setup crashtracking in the child.
        # The child process emulates a worker fork in the sense that we spawn a number of them in the parent and then
        # do a timed `waitpid()` anticipating ECHILD until they all exit.
        children = []
        for _ in range(5):
            # Fork happens after ddtrace started threads; see warning suppression note above.
            pid = os.fork()
            if pid == 0:
                rand_num = random.randint(0, 999999)
                base_name = f"echild_hang_{rand_num}"
                ct = utils.CrashtrackerWrapper(base_name=base_name)
                if not ct.start():
                    with open(err_file, "a") as f:
                        f.write("X")
                        sys.exit(-1)

                stdout_msg, stderr_msg = ct.logs()
                if not stdout_msg or not stderr_msg:
                    with open(err_file, "a") as f:
                        f.write("X")
                        sys.exit(-1)

                # Crashtracking is started.  Let's sleep for 100ms to give the parent a chance to do some stuff,
                # then crash.
                time.sleep(0.1)

                utils.disable_core_dumps()
                ctypes.string_at(0)
                sys.exit(-1)
            else:
                children.append(pid)

        # Wait for all children to exit.  It shouldn't take more than 5s, so fail if it does.
        timeout = 5  # seconds
        end_time = time.time() + timeout
        while True:
            if time.time() > end_time:
                raise AssertionError("Timed out waiting for children to exit")
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
                if pid == 0:
                    time.sleep(0.01)  # Avoid busy-wait when no child exited
            except ChildProcessError:
                break


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess(err=None)
def test_crashtracker_no_zombies():
    """
    If a process has been designated as the reaper for another process (either because it is the parent, it is marked
    as the init process for the given PID namespace, or it has been set as a subreaper), then it is responsible for
    harvesting the return status of its children.  If this is not done, then the entry is never removed from the
    process table for the terminated PID.  This is often not a problem, but we should still avoid unbounded resource
    leaks.
    """
    import ctypes
    import os
    import random
    import sys
    import time
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    import tests.crashtracker.utils as utils

    with utils.with_test_agent():
        err_file = "/tmp/zombie_error.log"

        # Set this process as a subreaper, since we want deparented children to be visible to us
        # (this emulates the behavior of a service which is PID 1 in a container)
        utils.set_cerulean_mollusk()

        # This is a rapid fan-out procedure.  We do a combination of terminations, aborts, segfaults, etc.,
        # hoping to elicit zombies.
        children = []
        for _ in range(5):
            # Fork happens after ddtrace started threads; see warning suppression note above.
            pid = os.fork()
            if pid == 0:
                rand_num = random.randint(0, 999999)
                base_name = f"no_zombies_{rand_num}"
                ct = utils.CrashtrackerWrapper(base_name=base_name)
                if not ct.start():
                    with open(err_file, "a") as f:
                        f.write("X")
                        sys.exit(-1)

                stdout_msg, stderr_msg = ct.logs()
                if not stdout_msg or not stderr_msg:
                    with open(err_file, "a") as f:
                        f.write("X")
                        sys.exit(-1)

                # Crashtracking is started.  Let's sleep for 100ms to give the parent a chance to do some stuff,
                # then crash.
                time.sleep(0.1)

                utils.disable_core_dumps()
                ctypes.string_at(0)
                sys.exit(-1)
            else:
                children.append(pid)

        # Wait for all children to exit.  It shouldn't take more than 5s, so fail if it does.
        timeout = 5  # seconds
        end_time = time.time() + timeout
        while True:
            if time.time() > end_time:
                raise AssertionError("Timed out waiting for children to exit")
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
                if pid == 0:
                    time.sleep(0.01)  # Avoid busy-wait when no child exited
            except ChildProcessError:
                break


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
@pytest.mark.subprocess()
def test_crashtracker_receiver_env_inheritance():
    """
    The receiver is spawned using execve() and doesn't automatically inherit the
    env, so we need to ensure specific env variables are explicitly passed
    """
    import ctypes
    import os
    import warnings

    # Suppress fork() deprecation warning in multi-threaded process (Python 3.12+)
    warnings.filterwarnings("ignore", category=DeprecationWarning)

    import tests.crashtracker.utils as utils

    test_env_key = "DD_CRASHTRACKING_ERRORS_INTAKE_ENABLED"
    test_env_value = "true"
    os.environ[test_env_key] = test_env_value

    with utils.with_test_agent() as client:
        ct = utils.CrashtrackerWrapper(base_name="env_inheritance")

        # Fork happens after ddtrace started threads; see warning suppression note above.
        pid = os.fork()
        if pid == 0:
            assert os.environ.get(test_env_key) == test_env_value

            assert ct.start()
            stdout_msg, stderr_msg = ct.logs()
            assert not stdout_msg, stdout_msg
            assert not stderr_msg, stderr_msg

            utils.disable_core_dumps()
            ctypes.string_at(0)
            sys.exit(-1)

        # Check for crash ping
        _ping = utils.get_crash_ping(client, service=ct.service)
        # Check for crash report
        report = utils.get_crash_report(client, service=ct.service)
        assert b"string_at" in report["body"]

    # Clean up
    os.environ.pop(test_env_key, None)


unhandled_exception_code = """
import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning)

import ddtrace.auto

class CustomError(Exception):
    pass

raise CustomError("crashtracker_unhandled_test_message")
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_unhandled_exception(run_python_code_in_subprocess):
    import json

    service = "test_crashtracker_unhandled_exception"
    with utils.with_test_agent() as client:
        env = os.environ.copy()
        env["DD_SERVICE"] = service
        _stdout, stderr, exitcode, _ = run_python_code_in_subprocess(unhandled_exception_code, env=env)

        # The process should exit with code 1, not a signal
        assert exitcode == 1
        assert b"CustomError" in stderr
        assert b"crashtracker_unhandled_test_message" in stderr

        report = utils.get_crash_report(client, service=service)
        body = json.loads(report["body"])
        message = json.loads(body["payload"]["logs"][0]["message"])

        error = message["error"]
        error_str = json.dumps(error)
        # The exception is defined in __main__
        assert "__main__.CustomError" in error_str
        # The exception message must NOT be reported to avoid leaking sensitive data
        assert "crashtracker_unhandled_test_message" not in error_str


@pytest.mark.subprocess(env={"DD_AGENTLESS_ENABLED": "true", "DD_API_KEY": "foobarkey"})
def test_crashtracker_uploads_to_the_intake_when_agentless():
    """Agentless must not pin crashtracking to a single, explicitly-computed endpoint.

    The crash-report (telemetry intake) and errors-intake uploads go to genuinely different
    hosts. Forcing one endpoint on both would send the errors-intake upload to the wrong host,
    so we pass no endpoint/api_key at all here - the receiver resolves both independently from
    DD_API_KEY/DD_SITE/_DD_DIRECT_SUBMISSION_ENABLED, which must be forwarded to it explicitly
    since its environment is not inherited (it's spawned via a raw execve).
    """
    from unittest import mock

    import ddtrace.internal.core.crashtracking as crashtracking

    captured = {}

    def fake_config(*args, **kwargs):
        captured["endpoint"] = args[7]
        captured["api_key"] = args[10] if len(args) > 10 else kwargs.get("api_key")
        return mock.MagicMock()

    def fake_receiver(args, env, *rest):
        captured["receiver_env"] = dict(env)
        return mock.MagicMock()

    with (
        mock.patch.object(crashtracking, "CrashtrackerConfiguration", fake_config),
        mock.patch.object(crashtracking, "CrashtrackerReceiverConfig", fake_receiver),
    ):
        crashtracking._get_args({})

    assert captured["endpoint"] is None
    assert captured["api_key"] is None
    assert captured["receiver_env"]["_DD_DIRECT_SUBMISSION_ENABLED"] == "true"
    assert captured["receiver_env"]["DD_API_KEY"] == "foobarkey"
    assert captured["receiver_env"]["DD_SITE"] == "datadoghq.com"


@pytest.mark.subprocess(env={"DD_API_KEY": "foobarkey"})
def test_crashtracker_uploads_to_the_agent_without_agentless():
    """An API key alone must not divert crash reports away from the agent."""
    from unittest import mock

    import ddtrace.internal.core.crashtracking as crashtracking

    captured = {}

    def fake_config(*args, **kwargs):
        captured["endpoint"] = args[7]
        captured["api_key"] = args[10] if len(args) > 10 else kwargs.get("api_key")
        return mock.MagicMock()

    def fake_receiver(args, env, *rest):
        captured["receiver_env"] = dict(env)
        return mock.MagicMock()

    with (
        mock.patch.object(crashtracking, "CrashtrackerConfiguration", fake_config),
        mock.patch.object(crashtracking, "CrashtrackerReceiverConfig", fake_receiver),
    ):
        crashtracking._get_args({})

    assert "intake" not in captured["endpoint"]
    assert captured["api_key"] is None
    assert "_DD_DIRECT_SUBMISSION_ENABLED" not in captured["receiver_env"]


def test_crashtracker_receiver_strips_ddtrace_run_bootstrap_from_pythonpath():
    """The receiver must not re-run ddtrace-run's sitecustomize.py bootstrap.

    ddtrace-run prepends its bootstrap dir to PYTHONPATH so the traced app auto-instruments.
    If the receiver process inherited that entry, its own interpreter would re-trigger the
    bootstrap and start a second, independently-configured copy of ddtrace (remote config
    poller, tracer, etc.), producing bogus telemetry/remote-config traffic to the agent.
    """
    import importlib.util
    import os
    from unittest import mock

    import ddtrace.internal.core.crashtracking as crashtracking

    spec = importlib.util.find_spec("ddtrace.bootstrap.sitecustomize")
    bootstrap_dir = os.path.dirname(spec.origin)
    other_dir = "/some/other/dir"

    captured = {}

    def fake_receiver(args, env, *rest):
        captured["receiver_env"] = dict(env)
        return mock.MagicMock()

    with (
        mock.patch.object(crashtracking, "CrashtrackerReceiverConfig", fake_receiver),
        mock.patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join([bootstrap_dir, other_dir])}),
    ):
        crashtracking._get_args({})

    pythonpath_entries = captured["receiver_env"]["PYTHONPATH"].split(os.pathsep)
    assert bootstrap_dir not in pythonpath_entries
    assert other_dir in pythonpath_entries


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_receiver_pythonpath_isolation(monkeypatch):
    """The receiver must import ddtrace.internal.native._native without triggering the bootstrap.

    Reproduces the regression from #19735: when PYTHONPATH contains the bootstrap directory
    (as both ddtrace-run and SSI prepend it), the receiver's interpreter would re-trigger
    ddtrace.bootstrap.preload and start a second, independently-configured copy of ddtrace.
    This test captures the actual receiver args and env, then launches Python with those
    settings to verify (a) the native extension is importable and (b) the preload is absent.
    """
    import importlib.util
    import subprocess
    from unittest import mock

    import ddtrace
    import ddtrace.internal.core.crashtracking as crashtracking

    receiver_spec = importlib.util.find_spec("ddtrace_commands._dd_crashtracker_receiver")
    assert receiver_spec is not None
    assert receiver_spec.origin is not None
    # Reconstruct the SSI layout: bootstrap/ and its parent (injected site-packages) are
    # both on PYTHONPATH so that ddtrace is importable without the bootstrap running.
    ddtrace_package_dir = os.path.dirname(ddtrace.__file__)
    bootstrap_dir = os.path.join(ddtrace_package_dir, "bootstrap")
    injected_site_packages = os.path.dirname(ddtrace_package_dir)
    pythonpath = [bootstrap_dir, injected_site_packages]
    pythonpath.extend(filter(None, os.environ.get("PYTHONPATH", "").split(os.pathsep)))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(pythonpath))

    receiver_args = None
    receiver_env = None

    def capture_receiver_config(args, env, *_rest):
        nonlocal receiver_args, receiver_env
        receiver_args = args
        receiver_env = env
        return mock.MagicMock()

    with mock.patch.object(crashtracking, "CrashtrackerReceiverConfig", capture_receiver_config):
        crashtracking._get_args(None)

    assert receiver_args is not None, "CrashtrackerReceiverConfig was never called"
    assert receiver_args[1] == receiver_spec.origin
    assert receiver_env is not None

    result = subprocess.run(
        [
            receiver_args[0],
            "-c",
            (
                "import sys; "
                "import ddtrace.internal.native._native; "
                "assert 'ddtrace.bootstrap.preload' not in sys.modules, "
                "repr(list(sys.modules))"
            ),
        ],
        env=receiver_env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_crashtracker_receiver_trailing_bootstrap_pythonpath_preserves_cwd():
    """Stripping bootstrap from a trailing-colon PYTHONPATH must not produce PYTHONPATH="".

    PYTHONPATH=<bootstrap>: splits into ["<bootstrap>", ""], and after removing the
    bootstrap entry only [""] remains. os.pathsep.join([""])  == "", and Python ignores
    PYTHONPATH="" (treats it as unset), so the receiver would lose the cwd entry.
    The fix substitutes "." so cwd remains reachable.
    """
    import importlib.util
    import os
    from unittest import mock

    import ddtrace.internal.core.crashtracking as crashtracking

    spec = importlib.util.find_spec("ddtrace.bootstrap.sitecustomize")
    bootstrap_dir = os.path.dirname(spec.origin)

    captured = {}

    def fake_receiver(args, env, *rest):
        captured["receiver_env"] = dict(env)
        return mock.MagicMock()

    # PYTHONPATH is exactly <bootstrap>: — one trailing colon representing cwd
    with (
        mock.patch.object(crashtracking, "CrashtrackerReceiverConfig", fake_receiver),
        mock.patch.dict(os.environ, {"PYTHONPATH": bootstrap_dir + os.pathsep}),
    ):
        crashtracking._get_args({})

    pythonpath = captured["receiver_env"].get("PYTHONPATH", "")
    assert pythonpath, "PYTHONPATH must not be empty — cwd entry was lost"
    entries = pythonpath.split(os.pathsep)
    assert bootstrap_dir not in entries
    # "." and "" are both valid cwd representations; the fix produces "."
    assert any(e in ("", ".") for e in entries), (
        f"Expected a cwd entry ('.' or '') in PYTHONPATH entries, got {entries!r}"
    )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_crashtracker_receiver_cwd_module_importable_with_trailing_bootstrap_pythonpath(tmp_path):
    """Receiver launched when PYTHONPATH=<bootstrap>: can still import a cwd-only module.

    Regression test for the case where stripping the bootstrap entry leaves PYTHONPATH=""
    which Python ignores, making any module that lives only in the working directory
    unreachable from the receiver subprocess.
    """
    import importlib.util
    import subprocess
    from unittest import mock

    import ddtrace.internal.core.crashtracking as crashtracking

    # Place a unique sentinel module only inside tmp_path
    module_name = "cwd_sentinel_module_for_crashtracker_test"
    (tmp_path / f"{module_name}.py").write_text("value = 42\n")

    spec = importlib.util.find_spec("ddtrace.bootstrap.sitecustomize")
    bootstrap_dir = os.path.dirname(spec.origin)

    receiver_args = None
    receiver_env = None

    def capture(args, env, *rest):
        nonlocal receiver_args, receiver_env
        receiver_args = list(args)
        receiver_env = dict(env)
        return mock.MagicMock()

    # Simulate ddtrace-run: PYTHONPATH=<bootstrap>:
    with (
        mock.patch.object(crashtracking, "CrashtrackerReceiverConfig", capture),
        mock.patch.dict(os.environ, {"PYTHONPATH": bootstrap_dir + os.pathsep}),
    ):
        crashtracking._get_args(None)

    assert receiver_args is not None, "CrashtrackerReceiverConfig was never called"

    # The probe script must live outside tmp_path
    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    probe_script = probe_dir / "probe.py"
    probe_script.write_text(f"import {module_name}; assert {module_name}.value == 42\n")

    # Run from tmp_path (where the sentinel module lives) with the script outside it.
    # Without the fix PYTHONPATH="" is ignored, cwd is not in sys.path, import fails.
    result = subprocess.run(
        [receiver_args[0], str(probe_script)],
        env=receiver_env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"cwd-only module not importable in receiver.\n"
        f"PYTHONPATH in receiver env: {receiver_env.get('PYTHONPATH')!r}\n"
        f"stderr: {result.stderr}"
    )


def test_crashtracker_receiver_preserves_empty_pythonpath_components():
    """Empty PYTHONPATH components mean cwd and must not be dropped.

    PYTHONPATH=:/opt/vendor is interpreted as [cwd, /opt/vendor]. Filtering on
    truthiness would drop that cwd entry, and if ddtrace is loaded from the
    working directory rather than site-packages the receiver would fail to
    import ddtrace.internal.native._native.
    """
    import importlib.util
    import os
    from unittest import mock

    import ddtrace.internal.core.crashtracking as crashtracking

    spec = importlib.util.find_spec("ddtrace.bootstrap.sitecustomize")
    bootstrap_dir = os.path.dirname(spec.origin)
    other_dir = "/opt/vendor"

    captured = {}

    def fake_receiver(args, env, *rest):
        captured["receiver_env"] = dict(env)
        return mock.MagicMock()

    with (
        mock.patch.object(crashtracking, "CrashtrackerReceiverConfig", fake_receiver),
        mock.patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join(["", bootstrap_dir, other_dir])}),
    ):
        crashtracking._get_args({})

    assert captured["receiver_env"]["PYTHONPATH"] == os.pathsep.join(["", other_dir])
