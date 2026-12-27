from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent

import pytest


# DEV: This test must pass ALWAYS. If this test fails, it means that something
# needs to be fixed somewhere. Please DO NOT skip this test under any
# circumstance!
@pytest.mark.subprocess(
    env=dict(
        DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true",
    ),
    parametrize={
        "DD_REMOTE_CONFIGURATION_ENABLED": ("1", "0"),
    },
)
def test_auto():
    import os
    import sys

    import ddtrace.auto  # noqa:F401

    assert "threading" not in sys.modules
    assert "socket" not in sys.modules
    assert "subprocess" not in sys.modules

    if os.getenv("DD_REMOTE_CONFIGURATION_ENABLED") == "0":
        # When unloading modules we must have the HTTP clients imported already
        assert "ddtrace.internal.http" in sys.modules

        # Verify that ddtrace's HTTP connections are backed by the native Rust
        # client and therefore have no Python socket dependency.  Even after
        # gevent nullifies socket primitives, the connections remain usable.
        import socket  # noqa:F401

        socket.create_connection = None
        socket.socket = None

        from ddtrace.internal.http import HTTPConnection  # noqa:F401

        conn = HTTPConnection("localhost")
        assert not hasattr(conn, "_create_connection"), (
            "HTTPConnection must not hold a reference to socket.create_connection (use the native Rust client instead)"
        )
        assert not hasattr(conn, "sock"), (
            "HTTPConnection must not hold a Python socket (use the native Rust client instead)"
        )


def test_pytest_with_gevent_and_ddtrace_auto():
    """
    Test that pytest works when a module imports ddtrace.auto and gevent is installed.

    This is a regression test for an issue where cleanup_loaded_modules() would delete
    modules from sys.modules while they were still being imported by pytest's assertion
    rewriter, causing a KeyError during import.

    The fix checks if a module's __spec__._initializing is True before deleting it.
    """
    pytest.importorskip("pytest")
    pytest.importorskip("gevent")

    # Create a temporary directory with test files
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir_path = Path(tmpdir)

        # Create a module that imports ddtrace.auto
        foo_module = tmpdir_path / "foo.py"
        foo_module.write_text(
            """import ddtrace.auto
A = 1
"""
        )

        # Create a test file that imports the module
        test_file = tmpdir_path / "test_foo.py"
        test_file.write_text(
            """from foo import A

def test_foo():
    assert A == 1
"""
        )

        # Run pytest as a subprocess with the current ddtrace on PYTHONPATH
        import os

        import ddtrace

        ddtrace_path = str(Path(ddtrace.__file__).parent.parent)
        env = os.environ.copy()
        # Prepend ddtrace path to PYTHONPATH to ensure we use the local version
        env["PYTHONPATH"] = ddtrace_path + os.pathsep + env.get("PYTHONPATH", "")

        result = subprocess.run(
            [sys.executable, "-m", "pytest", str(test_file), "-v"],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
        )

        # The test should pass without KeyError
        assert result.returncode == 0, f"pytest failed:\nSTDOUT:\n{result.stdout}\n\nSTDERR:\n{result.stderr}"
        assert "KeyError" not in result.stdout
        assert "KeyError" not in result.stderr
        assert "1 passed" in result.stdout


@pytest.mark.subprocess(env=dict(DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true"))
def test_dataclasses_not_unloaded():
    import ddtrace  # noqa

    import dataclasses

    @dataclasses.dataclass
    class A:
        x: int

    import ddtrace.auto  # noqa

    # Reload the module (if it was unloaded)
    import dataclasses  # noqa

    @dataclasses.dataclass
    class B(A):
        y: int

    b = B(x=1, y=2)

    assert b


@pytest.mark.subprocess(env=dict(DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true"))
def test_package_modules_not_unloaded():
    import sys
    import types

    import ddtrace  # noqa

    # A module of a package extracted from ddtrace, bridged under a ddtrace name, and a third-party module, both
    # imported after ddtrace, so the cleanup considers them.
    package = types.ModuleType("_ddtrace_fake")
    module = types.ModuleType("_ddtrace_fake.module")
    sys.modules["_ddtrace_fake"] = package
    sys.modules["_ddtrace_fake.module"] = module
    sys.modules["ddtrace.internal.fake_module"] = module
    sys.modules["fake_third_party"] = types.ModuleType("fake_third_party")

    from ddtrace.bootstrap.cloning import cleanup_loaded_modules

    cleanup_loaded_modules()

    assert sys.modules["_ddtrace_fake"] is package
    assert sys.modules["_ddtrace_fake.module"] is module
    assert sys.modules["ddtrace.internal.fake_module"] is module
    assert "fake_third_party" not in sys.modules


def test_numpy_not_unloaded(monkeypatch):
    """NumPy modules must not be unloaded by cleanup_loaded_modules()."""
    import sys
    import types
    import ddtrace
    from ddtrace.bootstrap import cloning

    monkeypatch.setattr(cloning, "enabled", True)
    monkeypatch.setattr(ddtrace, "LOADED_MODULES", frozenset())

    fake_np = types.ModuleType("numpy")
    fake_np.__spec__ = types.SimpleNamespace(_initializing=False)
    fake_np_core = types.ModuleType("numpy._core")
    fake_np_core.__spec__ = types.SimpleNamespace(_initializing=False)
    monkeypatch.setitem(sys.modules, "numpy", fake_np)
    monkeypatch.setitem(sys.modules, "numpy._core", fake_np_core)

    cloning.cleanup_loaded_modules()

    assert sys.modules.get("numpy") is fake_np
    assert sys.modules.get("numpy._core") is fake_np_core


@pytest.mark.subprocess(env=dict(DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE="true"))
def test_warnings_not_unloaded():
    """``logging.captureWarnings()`` must keep working after module cleanup.

    Regression test for #20875. ``logging`` is kept loaded (it is in
    ``KEEP_MODULES``) but ``warnings`` used to be unloaded, so
    ``logging.captureWarnings(True)`` patched a stale ``warnings`` module while
    ``warnings.warn()`` used the freshly re-imported one. Warnings then bypassed
    ``logging`` and were printed straight to stderr.
    """
    import ddtrace  # noqa

    import ddtrace.auto  # noqa  (runs cleanup_loaded_modules())

    import io
    import logging
    import sys
    import warnings

    assert logging.warnings is sys.modules["warnings"]

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("py.warnings")
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)

    logging.captureWarnings(True)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            warnings.warn("captureWarnings regression")
    finally:
        logging.captureWarnings(False)
        logger.removeHandler(handler)

    assert "captureWarnings regression" in stream.getvalue()


def test_uwsgi_gevent():
    """
    Test that we support uwsgi + gevent when threads are patched.
    """
    pytest.importorskip("gevent")

    # Create a temporary directory with test files
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir_path = Path(tmpdir)

        # Create the main app
        (tmpdir_path / "app.py").write_text(
            dedent(
                r"""
                import gevent.monkey

                gevent.monkey.patch_all()


                def app(environ, start_response):
                    status = "200 OK"
                    headers = [("Content-Type", "text/plain")]
                    start_response(status, headers)
                    return [b"Hello, World!\n"]
            """
            )
        )

        # Create the config
        (tmpdir_path / "config.ini").write_text(
            dedent(
                """
                [uwsgi]
                module = app:app
                master = true
                die-on-term = true
                post-buffering = true
                reload-mercy = 30
                worker-reload-mercy = 15
                need-app = true
                strict = true
                disable-write-exception = true
                single-interpreter = 1
                enable-threads = 1
                http = :8000
                chmod-socket = 666
                gevent = 10
                processes = 1
                lazy-apps = 1
                import = ddtrace.auto
            """
            )
        )

        proc = subprocess.Popen(
            ["uwsgi", "--ini", "config.ini"],
            cwd=tmpdir,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            # If we time out, it means uwsgi started successfully and is
            # running the app.
            proc.terminate()
            proc.wait()
        else:
            msg = "application is running successfully"
            raise AssertionError(msg)
