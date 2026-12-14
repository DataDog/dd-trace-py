from pathlib import Path
import subprocess
import sys
import time


def probe_indexes(wheel_dir: Path, index_urls: list[str], deadline: float) -> bool:
    for url in index_urls:
        # A failed or interrupted probe can leave a partial wheel in staging.
        for wheel in wheel_dir.glob("*.whl"):
            wheel.unlink()

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        command = [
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
            str(wheel_dir),
            "--pre",
            "ddtrace",
        ]
        try:
            result = subprocess.run(command, timeout=remaining, check=False)
        except subprocess.TimeoutExpired:
            print(f"S3 wheel probe timed out for {url}", flush=True)
            continue
        if result.returncode == 0:
            print(f"Successfully downloaded wheel from S3 ({url})", flush=True)
            return True
    return False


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
