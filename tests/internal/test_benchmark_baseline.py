import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("published_at, download_duration", [(1.35, 0.4), (1.65, 0.1)])
def test_s3_picks_up_wheel_during_final_interval(monkeypatch, tmp_path, published_at, download_duration):
    script = Path(__file__).resolve().parents[2] / ".gitlab/benchmarks/steps/poll-s3-wheel.py"
    spec = importlib.util.spec_from_file_location("poll_s3_wheel", script)
    assert spec is not None and spec.loader is not None
    poller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(poller)

    now = 0.0
    wheel = tmp_path / "ddtrace-4.17.0-py3-none-any.whl"

    def sleep(duration):
        nonlocal now
        now += duration

    def download(command, *, timeout, check):
        if now < published_at:
            sleep(0.03)
            return SimpleNamespace(returncode=1)

        assert timeout >= download_duration
        sleep(download_duration)
        wheel.touch()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(poller, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(poller, "subprocess", SimpleNamespace(run=download))

    assert poller.poll_s3(tmp_path, 2.0, 1.0, ["preferred", "secondary"])
    assert now <= 2.0
    assert wheel.is_file()
