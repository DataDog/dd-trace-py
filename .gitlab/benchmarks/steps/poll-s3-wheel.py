from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def probe_indexes(wheel_dir: Path, index_urls: list[str], deadline: float) -> bool:
    urls = iter(index_urls)
    next_url = next(urls, None)
    next_start = time.monotonic()
    probes: list[tuple[subprocess.Popen, str, Path]] = []
    with ExitStack() as cleanup:
        while (next_url is not None or probes) and (now := time.monotonic()) < deadline:
            for probe in probes.copy():
                process, url, directory = probe
                status = process.poll()
                if status is None:
                    continue
                probes.remove(probe)
                if status == 0:
                    wheel = next(directory.glob("*.whl"), None)
                    if wheel is not None:
                        wheel.replace(wheel_dir / wheel.name)
                        print(f"Successfully downloaded wheel from S3 ({url})", flush=True)
                        return True

            if next_url is not None and (not probes or now >= next_start):
                # Each probe stages its wheel separately so a partial download cannot be promoted.
                directory = Path(cleanup.enter_context(TemporaryDirectory(dir=wheel_dir)))
                process = _start_probe(next_url, directory)
                cleanup.callback(_stop_probe, process)
                probes.append((process, next_url, directory))
                next_url = next(urls, None)
                # Start the fallback with time left, even if the preferred download is still running.
                next_start = now + (deadline - now) * 0.8
                continue

            if probes:
                next_check = min(deadline, next_start) if next_url is not None else deadline
                time.sleep(min(0.05, max(0.0, next_check - time.monotonic())))
    return False


def _start_probe(url: str, directory: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--no-index",
            "--no-deps",
            "--only-binary=:all:",
            "--retries",
            "0",
            "--find-links",
            url,
            "--dest",
            str(directory),
            "--pre",
            "ddtrace",
        ]
    )


def _stop_probe(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.kill()
    process.wait()


def poll_s3(wheel_dir: Path, wait_budget: float, interval: float, index_urls: list[str]) -> bool:
    deadline = time.monotonic() + wait_budget
    # Leave room for another download attempt when a full sleep would reach the deadline.
    final_probe_at = deadline - min(60.0, wait_budget / 4)
    while time.monotonic() < deadline:
        if probe_indexes(wheel_dir, index_urls, deadline):
            return True
        now = time.monotonic()
        if now < final_probe_at:
            delay = min(interval, final_probe_at - now)
        else:
            # Keep checking for late arrivals if the last probe failed quickly.
            delay = min(interval, (deadline - now) / 2)
        if delay > 0:
            print(f"No S3 wheel yet; retrying in {delay:g}s...", flush=True)
            time.sleep(delay)

    return False


if __name__ == "__main__":
    wheel_dir, wait_budget, retry_interval, *index_urls = sys.argv[1:]
    interval = float(retry_interval)
    if interval < 0:
        raise SystemExit("BASELINE_S3_WAIT_INTERVAL_SECONDS must be non-negative")
    raise SystemExit(0 if poll_s3(Path(wheel_dir), float(wait_budget), interval, index_urls) else 1)
