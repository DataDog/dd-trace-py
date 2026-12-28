import json
import os
import subprocess

import bm


class Startup(bm.Scenario):
    import_ddtrace: bool
    import_ddtrace_auto: bool
    import_opentelemetry: bool
    ddtrace_run: bool
    import_flask: bool
    import_django: bool
    send_span: bool
    env: str

    # Not helpful for subprocess benchmarks
    cprofile_loops: int = 0

    def run(self):
        env = os.environ.copy()
        if self.env:
            parsed_env: dict[str, str] = json.loads(self.env)
            env.update(parsed_env)

        commands: list[str] = []
        if self.import_ddtrace:
            commands.append("import ddtrace")
        if self.import_ddtrace_auto:
            commands.append("import ddtrace.auto")
        if self.import_opentelemetry:
            # ddtrace sets up its OpenTelemetry providers when the application imports opentelemetry
            commands.append("from opentelemetry import trace")

        # Always do this last, we want to import/patch ddtrace first
        # DEV: We don't need to create/start an app, we just want to see the impact on import time
        #      with and without patching. We have other benchmarks to test overhead of requests.
        if self.import_flask:
            commands.append("import flask")
        if self.import_django:
            # `import django` doesn't really do anything, `django.core.management` is what `manage.py` uses
            commands.append("import django.core.management")

        if self.send_span:
            commands.append("from ddtrace.trace import tracer")
            commands.append("tracer.trace('test-x', service='bench-test').finish()")

        args = ["python", "-c"] + [";".join(commands)]

        if self.ddtrace_run:
            args = ["ddtrace-run"] + args

        def _(loops: int):
            for _ in range(loops):
                subprocess.check_call(args=args, env=env)

        yield _
