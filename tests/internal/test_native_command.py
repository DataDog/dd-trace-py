import os
import sys

import pytest

from ddtrace.internal.native import run_command


def test_run_command_captures_output_and_exit_code():
    code, stdout, stderr = run_command(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"],
        timeout=30,
    )

    assert (code, stdout.strip(), stderr.strip()) == (3, b"out", b"err")


@pytest.mark.skipif(sys.platform != "linux", reason="needs a filesystem that accepts any bytes in names")
def test_run_command_passes_undecodable_arguments(tmp_path):
    name = os.fsdecode(b"dir-\xff")
    (tmp_path / name).mkdir()

    code, stdout, _ = run_command(["ls"], timeout=30, cwd=str(tmp_path))

    assert code == 0
    assert stdout.strip() == b"dir-\xff"
    assert run_command(["test", "-d", name], timeout=30, cwd=str(tmp_path))[0] == 0


def test_run_command_times_out():
    with pytest.raises(TimeoutError):
        run_command([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.2)


def test_run_command_rejects_invalid_timeout():
    with pytest.raises(ValueError):
        run_command(["true"], timeout=-1)


@pytest.mark.skipif(sys.platform == "win32", reason="SIGCHLD is Unix-only")
@pytest.mark.subprocess()
def test_run_command_keeps_output_when_sigchld_is_ignored():
    import signal

    from ddtrace.internal.native import run_command

    signal.signal(signal.SIGCHLD, signal.SIG_IGN)

    assert run_command(["sh", "-c", "printf out"], timeout=30) == (0, b"out", b"")
