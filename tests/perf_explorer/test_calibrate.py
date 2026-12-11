"""Agent calibration: parsing what the Agent forwarded, and refusing to run without credentials."""

from __future__ import annotations

import subprocess

from perf_explorer import calibrate
import pytest


_T = "2026-12-02 18:12:54 UTC | TRACE | DEBUG | (pkg/trace/writer/trace.go:345 in recordEvent) | "
LOG = "\n".join(
    [
        _T + "Serializing 3 tracer payloads.",
        _T + "Flushed traces to the API; time: 213.4ms, bytes: 59423",
        _T + "Serializing 1 tracer payloads.",
        _T + "Flushed traces to the API; time: 1.2s, bytes: 577",
        _T + "Flushed stats to the API; time: 91ms, bytes: 813",
        "2026-12-02 18:13:11 UTC | CORE | INFO | something about the api key ending with abcde",
    ]
)


def test_forwarded_bytes_come_only_from_trace_flush_lines(monkeypatch):
    monkeypatch.setattr(calibrate, "_docker", lambda *a, **k: subprocess.CompletedProcess(a, 0, LOG, ""))
    assert calibrate._agent_forwarded() == {"flushes": 2, "tracer_payloads": 4, "bytes_compressed": 60000}


def test_log_excerpt_drops_lines_that_mention_a_key(monkeypatch):
    monkeypatch.setattr(calibrate, "_docker", lambda *a, **k: subprocess.CompletedProcess(a, 0, LOG, ""))
    excerpt = calibrate._agent_log_excerpt()
    assert any("Flushed traces" in line for line in excerpt)
    assert not any("key" in line.lower() for line in excerpt)


def test_calibrate_needs_a_credentials_file(tmp_path):
    with pytest.raises(SystemExit, match="no Agent credentials file"):
        calibrate.calibrate(tmp_path, "base", {}, tmp_path / "missing.env", image="unused")
