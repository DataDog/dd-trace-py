import os
from pathlib import Path
import re
import signal
import sys

import pytest

from ddtrace.internal import ipc
from ddtrace.internal.ipc import SharedStringFile


def test_shared_string_file_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)

    ssf = SharedStringFile("roundtrip")
    assert ssf.put("hello")
    assert ssf.put("world")
    assert ssf.peekall() == ["hello", "world"]
    assert ssf.snatchall() == ["hello", "world"]
    assert ssf.peekall() == []


def test_shared_string_file_uncreatable(tmp_path, monkeypatch):
    # A shared file we cannot even create degrades to a no-op instead of raising.
    # A regular file standing in for the temp dir gives ENOTDIR, which -- unlike
    # a read-only directory -- root cannot bypass either.
    blocker = tmp_path / "not-a-dir"
    blocker.touch()
    monkeypatch.setattr(ipc, "TMPDIR", blocker)

    ssf = SharedStringFile("nope")

    assert ssf.filename is None
    assert not ssf.put("hello")
    assert ssf.peekall() == []
    assert ssf.snatchall() == []
    with ssf.lock_exclusive() as f:
        assert ssf.peekall_unlocked(f) == []


@pytest.mark.parametrize("mode", ["r+b", "rb"])
def test_shared_string_file_permission_error_disables(tmp_path, monkeypatch, mode):
    # A file we cannot open (e.g. owned by another user after dropping
    # privileges) must not make callers fail, and must not be retried.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)
    ssf = SharedStringFile("denied")
    assert ssf.put("hello")

    calls = []

    def denied(path, _mode):
        calls.append(path)
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(ipc, "open_file", denied)

    lock = ssf.lock_exclusive if mode == "r+b" else ssf.lock_shared
    with lock() as f:
        assert ssf.peekall_unlocked(f) == []

    assert ssf.filename is None
    assert len(calls) == 1

    # No further attempts to open the file are made.
    assert ssf.peekall() == []
    assert not ssf.put("world")
    with lock() as f:
        assert ssf.peekall_unlocked(f) == []
    assert len(calls) == 1


def test_shared_string_file_transient_error_not_disabling(tmp_path, monkeypatch):
    # A transient failure degrades the current operation only.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)
    ssf = SharedStringFile("transient")
    assert ssf.put("hello")

    filename = ssf.filename
    real_open_file = ipc.open_file

    def missing(path, mode):
        raise FileNotFoundError(2, "No such file or directory", path)

    monkeypatch.setattr(ipc, "open_file", missing)
    assert ssf.peekall() == []
    assert ssf.filename == filename

    monkeypatch.setattr(ipc, "open_file", real_open_file)
    assert ssf.peekall() == ["hello"]


@pytest.mark.skipif(
    not hasattr(os, "getuid") or os.getuid() == 0,
    reason="needs POSIX permissions enforced against a non-root user",
)
def test_shared_string_file_existing_file_not_owned(tmp_path, monkeypatch):
    # The real-world scenario: the shared file already exists and the current
    # process has no permission on it.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)
    path = tmp_path / "unowned"
    path.touch()
    os.chmod(path, 0o000)

    ssf = SharedStringFile("unowned")
    assert ssf.filename is None or Path(ssf.filename) == path

    # Whatever failed, no exception escapes to the caller.
    assert ssf.peekall() == []
    assert not ssf.put("hello")
    with ssf.lock_exclusive() as f:
        assert ssf.peekall_unlocked(f) == []
    assert ssf.filename is None


# errno 13 makes OSError construct a PermissionError, so the transient case uses
# EIO to stay a plain OSError and exercise the other branch of _try_open.
@pytest.mark.parametrize("errno_", [13, 5], ids=["permission-denied", "transient"])
def test_shared_string_file_fallback_write_reports_failure(tmp_path, monkeypatch, errno_):
    # A write that lands in the fallback must report failure. Callers such as
    # Config._add_extra_service memoize on a True return and never retry, so
    # claiming success would silently drop the value for good.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)
    ssf = SharedStringFile("fallback")

    def failing(path, mode):
        raise OSError(errno_, "nope", path)

    monkeypatch.setattr(ipc, "open_file", failing)

    assert not ssf.put("hello")
    with ssf.lock_exclusive() as f:
        assert not ssf.put_unlocked(f, "hello")

    # And nothing was actually stored: the real file is still empty.
    monkeypatch.undo()
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)
    assert SharedStringFile("fallback").peekall() == []


@pytest.fixture
def private_files(monkeypatch):
    # Track private files in a fresh registry, without installing the exit hooks
    # in the test process.
    registry = {}
    monkeypatch.setattr(ipc, "_private_files", registry)
    monkeypatch.setattr(ipc, "_atexit_registered", True)
    monkeypatch.setattr(ipc, "_exit_signal_registered", True)
    monkeypatch.setattr(ipc, "_exiting_pid", None)
    return registry


def test_shared_string_file_private_removed_at_exit(tmp_path, monkeypatch, private_files):
    # A file created without a name is private to this process, so the exit
    # hook removes it. A named file is shared with other processes and is kept.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)

    private = SharedStringFile()
    named = SharedStringFile("named")
    assert private.put("hello")
    assert private_files == {private.filename: os.getpid()}

    ipc._remove_private_files()

    assert not Path(private.filename).exists()
    assert Path(named.filename).exists()
    assert private_files == {}

    # Running the hook again, with the file already gone, is harmless.
    ipc._remove_private_files()


def test_shared_string_file_private_kept_by_other_process(tmp_path, monkeypatch, private_files):
    # A forked child inherits the registry but must not remove the file of the
    # process that created it.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)

    private = SharedStringFile()
    private_files[private.filename] = os.getpid() + 1

    ipc._remove_private_files()

    assert Path(private.filename).exists()
    assert private.filename in private_files


def test_shared_string_file_private_uncreatable_not_registered(tmp_path, monkeypatch, private_files):
    blocker = tmp_path / "not-a-dir"
    blocker.touch()
    monkeypatch.setattr(ipc, "TMPDIR", blocker)

    assert SharedStringFile().filename is None
    assert private_files == {}


@pytest.mark.skipif(sys.platform == "win32", reason="Windows opens shared files with OPEN_ALWAYS")
def test_shared_string_file_private_recreated_when_removed(tmp_path, monkeypatch, private_files):
    # A fork that outlives the process that created the file, or a process that
    # handled an exit signal and kept running, still uses the file after it was
    # removed. It creates the file again and becomes the process that removes it.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)
    private = SharedStringFile()
    filename = private.filename
    private_files[filename] = os.getpid() + 1
    Path(filename).unlink()

    assert private.put("hello")
    assert private.filename == filename
    assert private.peekall() == ["hello"]
    assert private_files == {filename: os.getpid()}

    ipc._remove_private_files()
    assert not Path(filename).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows opens shared files with OPEN_ALWAYS")
def test_shared_string_file_private_not_recreated_after_exit_hook(tmp_path, monkeypatch, private_files):
    # A thread still running while the process exits must not create the file
    # again after the exit hook removed it, or nothing would remove it.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)
    private = SharedStringFile()

    ipc._remove_private_files_at_exit()

    assert not private.put("hello")
    assert private.snatchall() == []
    assert os.listdir(tmp_path) == []
    assert private_files == {}


def test_shared_string_file_private_not_recreatable_disables(tmp_path, monkeypatch, private_files):
    # If the file cannot be created again, the shared file is disabled rather
    # than failing on every access.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)
    private = SharedStringFile()
    Path(private.filename).unlink()
    tmp_path.chmod(0o500)
    try:
        if os.access(tmp_path, os.W_OK):
            pytest.skip("needs POSIX permissions enforced against a non-root user")
        assert not private.put("hello")
        assert private.filename is None
    finally:
        tmp_path.chmod(0o700)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows opens shared files with OPEN_ALWAYS")
def test_shared_string_file_named_removed_not_disabling(tmp_path, monkeypatch, private_files):
    # A named file can be created again by another process, so a missing one
    # only fails the current operation.
    monkeypatch.setattr(ipc, "TMPDIR", tmp_path)
    named = SharedStringFile("named")
    Path(named.filename).unlink()

    assert not named.put("hello")
    assert named.filename is not None


_HEX_FILE = re.compile(r"^[0-9a-f]{16}$")


def _hex_files(directory):
    return [p for p in os.listdir(directory) if _HEX_FILE.match(p)]


@pytest.fixture
def run_with_tmpdir(python_process, tmp_path):
    # Run code in a fresh interpreter whose temp dir is a directory of its own,
    # with remote configuration enabled so ddtrace creates the extra services
    # queue file.
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()

    def run(code):
        result = python_process(
            code,
            env={
                **os.environ,
                "TMPDIR": str(tmpdir),
                "DD_REMOTE_CONFIGURATION_ENABLED": "true",
                "AWS_LAMBDA_FUNCTION_NAME": None,
            },
        )
        return result, tmpdir

    return run


def test_extra_services_queue_file_removed_at_exit(run_with_tmpdir):
    # Every Python process that imports ddtrace with remote configuration
    # enabled creates the extra services queue file. It must not outlive the
    # process, or short-lived processes slowly exhaust the temp dir inodes.
    result, tmpdir = run_with_tmpdir(
        """
import os
from ddtrace import config

filename = config._extra_services_queue.filename
assert os.path.exists(filename)
print(filename)
"""
    )

    assert result.returncode == 0, result.stderr.decode()
    filename = Path(result.stdout.decode().strip().splitlines()[-1])
    assert _HEX_FILE.match(filename.name)
    assert not filename.exists()
    assert _hex_files(tmpdir) == []


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_extra_services_queue_file_kept_for_forks(run_with_tmpdir):
    # A forked child that exits normally runs the exit hooks it inherited, but
    # must leave the file in place for the parent, which reads it.
    result, tmpdir = run_with_tmpdir(
        """
import os
import sys

from ddtrace import config

queue = config._extra_services_queue
pid = os.fork()
if pid == 0:
    queue.put("child-service")
    sys.exit(0)
_, status = os.waitpid(pid, 0)
assert status == 0, status
assert os.path.exists(queue.filename)
assert queue.snatchall() == ["child-service"]
print(queue.filename)
"""
    )

    assert result.returncode == 0, result.stderr.decode()
    assert not Path(result.stdout.decode().strip().splitlines()[-1]).exists()
    assert _hex_files(tmpdir) == []


@pytest.mark.skipif(not hasattr(signal, "SIGTERM") or sys.platform == "win32", reason="needs POSIX signals")
def test_extra_services_queue_file_removed_on_sigterm(run_with_tmpdir):
    # A process stopped by SIGTERM skips the exit hooks, so the file must be
    # removed by the exit signal handler instead.
    result, tmpdir = run_with_tmpdir(
        """
import os
import signal
import sys

from ddtrace import config

print(config._extra_services_queue.filename)
sys.stdout.flush()
os.kill(os.getpid(), signal.SIGTERM)
"""
    )

    assert result.returncode == -signal.SIGTERM, result.stderr.decode()
    assert not Path(result.stdout.decode().strip().splitlines()[-1]).exists()
    assert _hex_files(tmpdir) == []
