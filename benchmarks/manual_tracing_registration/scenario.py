"""Measure manual tracing initialization with eager and deferred global setup."""

from collections.abc import Callable
from collections.abc import Generator
import os
import subprocess  # nosec B404
import sys

import bm


class ManualTracingRegistration(bm.Scenario):  # type: ignore[misc]
    deferred: bool
    cprofile_loops: int = 0

    def run(self) -> Generator[Callable[[int], None], None, None]:
        environment = os.environ.copy()
        environment["_DD_GLOBAL_TRACER_INIT"] = "false" if self.deferred else "true"
        command = [sys.executable, "-c", "import ddtrace.contrib"]

        def run_registration(loops: int) -> None:
            for _ in range(loops):
                subprocess.check_call(command, env=environment)  # nosec B603 -- fixed interpreter and source

        yield run_registration
