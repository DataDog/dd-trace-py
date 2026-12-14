import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def s3_poller():
    script = Path(__file__).resolve().parents[2] / ".gitlab/benchmarks/steps/poll-s3-wheel.py"
    spec = importlib.util.spec_from_file_location("poll_s3_wheel", script)
    assert spec is not None and spec.loader is not None
    poller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(poller)
    return poller


@pytest.fixture
def clock(s3_poller, monkeypatch):
    clock = SimpleNamespace(now=0.0)

    def sleep(duration):
        clock.now += duration

    monkeypatch.setattr(s3_poller, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    return clock


class _Probe:
    def __init__(self, clock, duration, directory, source, success):
        self.clock = clock
        self.finished_at = clock.now + duration
        self.wheel = directory / "ddtrace-4.17.0-py3-none-any.whl"
        self.wheel.write_text("partial wheel")
        self.source = source
        self.success = success
        self.returncode = None

    def poll(self):
        if self.returncode is None and self.clock.now >= self.finished_at:
            self.returncode = 0 if self.success else 1
            if self.success:
                self.wheel.write_text(self.source)
        return self.returncode

    def kill(self):
        self.returncode = -9

    def wait(self):
        assert self.poll() is not None


@pytest.mark.parametrize("published_at, download_duration", [(1.35, 0.4), (1.65, 0.1)])
def test_s3_picks_up_late_wheel(s3_poller, clock, monkeypatch, tmp_path, published_at, download_duration):
    def start_probe(url, directory):
        available = clock.now >= published_at
        return _Probe(clock, download_duration if available else 0.03, directory, url, available)

    monkeypatch.setattr(s3_poller, "_start_probe", start_probe)

    assert s3_poller.poll_s3(tmp_path, 2.0, 1.0, ["preferred", "fallback"])
    assert clock.now <= 2.0
    assert (tmp_path / "ddtrace-4.17.0-py3-none-any.whl").is_file()


@pytest.mark.parametrize("preferred_duration, expected", [(20.0, "fallback"), (1.8, "preferred")])
def test_s3_gives_both_indexes_time_to_finish(s3_poller, clock, monkeypatch, tmp_path, preferred_duration, expected):
    probes = {}

    def start_probe(url, directory):
        duration = preferred_duration if url == "preferred" else 0.15
        probe = _Probe(clock, duration, directory, url, url == "preferred" or expected == "fallback")
        probes[url] = probe
        return probe

    monkeypatch.setattr(s3_poller, "_start_probe", start_probe)

    assert s3_poller.probe_indexes(tmp_path, ["preferred", "fallback"], deadline=2.0)
    assert list(probes) == ["preferred", "fallback"]
    assert probes["preferred"].returncode == (0 if expected == "preferred" else -9)
    assert clock.now <= 2.0
    wheels = list(tmp_path.iterdir())
    assert len(wheels) == 1
    assert wheels[0].read_text() == expected
