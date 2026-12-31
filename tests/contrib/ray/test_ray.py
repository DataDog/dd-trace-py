from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest.mock import Mock

import pytest
import ray
from ray.util.tracing import tracing_helper

from ddtrace.contrib.internal.ray.constants import DD_RAY_TRACE_CTX
from ddtrace.internal.utils.version import parse_version
from tests.utils import TracerTestCase
from tests.utils import override_config
from tests.utils import terminate_process_group


RAY_SNAPSHOT_IGNORES = [
    # Ray-specific dynamic values that change between runs
    "meta.ray.job_id",
    "meta.ray.node_id",
    "meta.ray.worker_id",
    "meta.ray.actor_id",
    "meta.ray.task_id",
    "meta.ray.submission_id",
    "meta.ray.hostname",
    "meta.ray.namespace",
    "meta.ray.gcs_address",
    "meta.ray.version",
    "meta.ray.pid",
    "meta.tracestate",
    "meta.traceparent",
    "meta.error.message",
    "meta.ray.job.message",
    "meta.error.stack",
    "meta._dd.base_service",
    "meta._dd.hostname",
    # Worker processes can report this process-level tracer setting independently.
    "meta._dd.sdk.otlp_export",
    # Actor method empty arguments are encoded differently between ray versions
    "meta.ray.actor_method.args",
    # Base service sometimes gets set to a different value in CI than in the local environment,
    # ignore it to make the tests pass in both environments
    "meta._dd.base_service",
    "meta._dd.hostname",
    # Tasks and actor methods run in worker processes, which carry their own process-level tags
    "meta._dd.tags.process",
    "meta.language",
    "metrics._dd.top_level",
    "metrics._dd.partial_version",
    "metrics._dd.was_long_running",
    "meta.ray.version",
    "meta.ray.namespace",
    "meta.ray.gcs_address",
    "meta.ray.dashboard_url",
    # Task scheduling-hint tags are function-specific and vary across tests/environments
    "meta.ray.task.function_module",
    "meta.ray.task.function_qualname",
    # Actor-method identity tags are class-specific and may not appear in older snapshots
    "meta.ray.actor.class_name",
    "meta.ray.actor.module_name",
    "meta.ray.actor.method_name",
    # Ray job-info close-time tags (added by span_manager enhancements)
    "meta.ray.job.start_time_ms",
    "meta.ray.job.end_time_ms",
    "meta.ray.job.driver_node_id",
    "meta.ray.job.driver_agent_http_address",
    "meta.ray.job.has_runtime_env",
    "metrics.ray.job.start_time_ms",
    "metrics.ray.job.end_time_ms",
    "metrics.ray.job.has_runtime_env",
]


# Workers read their own settings from the environment: they submit work too, and a short flush interval
# keeps their spans from being lost when Ray stops them.
WORKER_ENV = {"DD_TRACE_RAY_SUBMISSION_SPANS_ENABLED": "true", "DD_TRACE_WRITER_INTERVAL_SECONDS": "0.1"}

# Ray 2.60 removed local_mode. Older versions keep it: their actors are not traced in a real local cluster.
LOCAL_MODE = {"local_mode": True} if parse_version(ray.__version__) < (2, 60) else {}


def test_parse_ignored_actors_returns_actor_method_mapping():
    from ddtrace.contrib.internal.ray.patch import _parse_ignored_actors

    assert _parse_ignored_actors("") == {}
    assert _parse_ignored_actors('{"IgnoredCounter": ["increment"], "IgnoredActor": "*"}') == {
        "IgnoredCounter": frozenset({"increment"}),
        "IgnoredActor": frozenset({"*"}),
    }


class TestRayIntegration(TracerTestCase):
    """Test Ray integration with actual cluster setup and job submission"""

    # Workers are started after the snapshot fixture so they inherit the test-session headers, and shut down
    # before the snapshot is verified.
    @pytest.fixture(autouse=True)
    def ray_cluster(self, snapshot):
        with override_config("ray", dict(submission_spans=True)):
            # Configure Ray with minimal resource usage for CI
            ray.init(
                _tracing_startup_hook="ddtrace.contrib.ray:setup_tracing",
                runtime_env={"env_vars": WORKER_ENV},
                **LOCAL_MODE,
                num_cpus=1,
                num_gpus=0,
                object_store_memory=78643200,
                include_dashboard=False,
                log_to_driver=False,
            )
            tracing_helper._global_is_tracing_enabled = False
            yield
            time.sleep(1)  # Let workers flush (see WORKER_ENV) before Ray stops them.
            ray.shutdown()

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_simple_task", ignores=RAY_SNAPSHOT_IGNORES)
    def test_simple_task(self):
        @ray.remote
        def add_one(x):
            return x + 1

        futures = [add_one.remote(i) for i in range(2)]  # Reduced from 4 to 2 tasks
        results = ray.get(futures)
        assert results == [1, 2], f"Unexpected results: {results}"

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_task_error", ignores=RAY_SNAPSHOT_IGNORES)
    def test_task_error(self):
        @ray.remote
        def add_one(x):
            raise ValueError("foo")
            return 0

        futures = [add_one.remote(i) for i in range(2)]  # Reduced from 4 to 2 tasks
        with pytest.raises(ValueError):
            ray.get(futures)

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_simple_actor", ignores=RAY_SNAPSHOT_IGNORES)
    def test_simple_actor(self):
        @ray.remote
        class Counter:
            def __init__(self, **kwargs):
                self.value = 0

            def increment(self):
                self.value += 1
                return self.value

            def get_value(self):
                return self.value

            def increment_and_get(self):
                self.increment()
                return self.get_value()

            def increment_get_and_double(self):
                value = self.increment_and_get()
                return value * 2

        counter_actor = Counter.remote()
        current_value = ray.get(counter_actor.increment_get_and_double.remote())

        assert current_value == 2, f"Unexpected result: {current_value}"

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_ignored_actors", ignores=RAY_SNAPSHOT_IGNORES)
    def test_ignored_actors(self):
        @ray.remote
        class _InternalActor:
            def one(self):
                return 1

        actor = _InternalActor.remote()
        current_value = ray.get(actor.one.remote())
        assert current_value == 1, f"Unexpected result: {current_value}"

        class MockDeniedActor:
            def get_value(self):
                return 42

        MockDeniedActor.__module__ = "ray.data._internal"
        MockDeniedActor = ray.remote(MockDeniedActor)

        denied_actor = MockDeniedActor.remote()
        value = ray.get(denied_actor.get_value.remote())
        assert value == 42, f"Unexpected result: {value}"

    def test_configurable_ignored_actor_methods(self):
        with override_config(
            "ray",
            dict(
                ignored_actors={"PartiallyIgnoredCounter": frozenset({"increment"}), "IgnoredCounter": frozenset({"*"})}
            ),
        ):

            @ray.remote
            class PartiallyIgnoredCounter:
                def increment(self):
                    return 1

                def get_value(self):
                    return 1

            @ray.remote
            class IgnoredCounter:
                def increment(self):
                    return 1

            partially_ignored_actor = PartiallyIgnoredCounter.remote()
            ignored_actor = IgnoredCounter.remote()

            partially_ignored_result = ray.get(partially_ignored_actor.increment.remote())
            traced_result = ray.get(partially_ignored_actor.get_value.remote())
            ignored_result = ray.get(ignored_actor.increment.remote())

            assert partially_ignored_result == 1
            assert ignored_result == 1
            assert traced_result == 1

            partially_ignored_params = [p.name for p in partially_ignored_actor._ray_method_signatures["increment"]]
            traced_params = [p.name for p in partially_ignored_actor._ray_method_signatures["get_value"]]
            ignored_params = [p.name for p in ignored_actor._ray_method_signatures["increment"]]

            assert DD_RAY_TRACE_CTX not in partially_ignored_params
            assert DD_RAY_TRACE_CTX not in ignored_params
            assert DD_RAY_TRACE_CTX in traced_params

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_ignored_tasks", ignores=RAY_SNAPSHOT_IGNORES)
    def test_ignored_tasks(self):
        """Test that tasks from modules in RAY_TASK_MODULE_DENYLIST are not traced."""

        def mock_denied_task(x):
            return x + 1

        # Set the module to be in the denylist
        mock_denied_task.__module__ = "ray.data._internal"
        mock_denied_task = ray.remote(mock_denied_task)

        # Submit the task and verify it executes correctly
        result = ray.get(mock_denied_task.remote(41))
        assert result == 42, f"Unexpected result: {result}"

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_nested_tasks", ignores=RAY_SNAPSHOT_IGNORES)
    def test_nested_tasks(self):
        @ray.remote
        def add_one(x):
            return x + 1

        @ray.remote
        def submit_addition_task(x):
            futures = add_one.remote(x + 1)
            return ray.get(futures)

        future = submit_addition_task.remote(2)
        results = ray.get(future)
        assert results == 4, f"Unexpected results: {results}"

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_actor_and_task", ignores=RAY_SNAPSHOT_IGNORES)
    def test_actor_and_task(self):
        @ray.remote
        def compute_value(x):
            return x + 1

        @ray.remote
        def batch_compute(values):
            futures = [compute_value.remote(val) for val in values]
            return ray.get(futures)

        @ray.remote
        class ComputationManager:
            def __init__(self, **kwargs):
                self.computation_count = 0
                self.results = []

            def increment_count(self):
                self.computation_count += 1
                return self.computation_count

            def get_count(self):
                return self.computation_count

            def add_result(self, result):
                self.results.append(result)
                return len(self.results)

            def get_results(self):
                return self.results

            def compute_and_store(self, values):
                self.increment_count()

                future = batch_compute.remote(values)
                results = ray.get(future)

                for result in results:
                    self.add_result(result)

                return {
                    "computation_count": self.get_count(),
                    "results": set(results),
                    "total_stored": len(self.get_results()),
                }

        manager = ComputationManager.remote()
        result = ray.get(manager.compute_and_store.remote([2, 3, 4]))
        assert result == {
            "computation_count": 1,
            "results": {3, 4, 5},
            "total_stored": 3,
        }, f"Unexpected results: {result['results']}"

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_actor_interactions", ignores=RAY_SNAPSHOT_IGNORES)
    # local_mode also traces actor __init__, which a real cluster doesn't; skip it to share one snapshot.
    @override_config(
        "ray", dict(ignored_actors={"Sender": frozenset({"__init__"}), "Receiver": frozenset({"__init__"})})
    )
    def test_actor_interactions(self):
        @ray.remote
        class Sender:
            def __init__(self, **kwargs):
                self.sent_count = 0

            def send_message(self, receiver, message):
                self.sent_count += 1
                future = receiver.receive_message.remote(message)
                return ray.get(future)

            def get_sent_count(self):
                return self.sent_count

        @ray.remote
        class Receiver:
            def __init__(self, **kwargs):
                self.received_messages = []

            def receive_message(self, message):
                self.received_messages.append(message)
                return f"received: {message}"

            def get_messages(self):
                return self.received_messages

        @ray.remote
        def run_test():
            sender = Sender.remote()
            receiver = Receiver.remote()

            result = ray.get(sender.send_message.remote(receiver, "hello"))
            sent_count = ray.get(sender.get_sent_count.remote())
            messages = ray.get(receiver.get_messages.remote())
            return result, sent_count, messages

        result, sent_count, messages = ray.get(run_test.remote())

        assert result == "received: hello"
        assert sent_count == 1
        assert messages == ["hello"]

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_core_api_deactivated", ignores=RAY_SNAPSHOT_IGNORES)
    def test_core_api_deactivated(self):
        @ray.remote
        def add_one(x):
            return x + 1

        done, running = ray.wait([add_one.remote(42)], num_returns=1, timeout=60)
        assert running == [], f"Expected no running tasks, got {len(running)}"
        assert ray.get(done) == [43], f"Expected done to be [43], got {done}"

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_simple_get", ignores=RAY_SNAPSHOT_IGNORES)
    def test_simple_get(self):
        with override_config("ray", dict(trace_core_api=True)):

            @ray.remote
            def add_one(x):
                return x + 1

            results = ray.get([add_one.remote(x) for x in range(1)])
            assert results == [1], f"Expected [1], got {results}"

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_simple_wait", ignores=RAY_SNAPSHOT_IGNORES)
    def test_simple_wait(self):
        with override_config("ray", dict(trace_core_api=True)):

            @ray.remote
            def add_one(x):
                return x + 1

            done, running = ray.wait([add_one.remote(42)], num_returns=1, timeout=60)
            assert running == [], f"Expected no running tasks, got {len(running)}"
            assert ray.get(done) == [43], f"Expected done to be [43], got {done}"

    @pytest.mark.snapshot(token="tests.contrib.ray.test_ray.test_simple_put", ignores=RAY_SNAPSHOT_IGNORES)
    def test_simple_put(self):
        with override_config("ray", dict(trace_core_api=True)):

            @ray.remote
            def add_one(x):
                return x + 1

            answer = 42
            object_ref = ray.put(answer)
            futures = [add_one.remote(object_ref)]
            results = ray.get(futures)
            assert results == [43], f"Unexpected results: {results}"

    @pytest.mark.snapshot(
        token="tests.contrib.ray.test_ray.test_args_kwargs", ignores=RAY_SNAPSHOT_IGNORES, wait_for_num_traces=2
    )
    def test_args_kwargs(self):
        # Workers are separate processes, so they need the setting in their own environment.
        ARGS_KWARGS_ENV = {"env_vars": {"DD_TRACE_RAY_ARGS_KWARGS": "true"}}
        with override_config("ray", dict(trace_args_kwargs=True)):

            @ray.remote(runtime_env=ARGS_KWARGS_ENV)
            def add_one(x, y=1):
                return x + y

            results = ray.get(add_one.remote(1, y=2))
            assert results == 3, f"Unexpected results: {results}"

            @ray.remote(runtime_env=ARGS_KWARGS_ENV)
            class Counter:
                def __init__(self, **kwargs):
                    self.value = 0

                def increment(self, x, y=1):
                    self.value += x + y
                    return self.value

            counter_actor = Counter.remote()
            current_value = ray.get(counter_actor.increment.remote(1, y=2))

            assert current_value == 3, f"Unexpected result: {current_value}"


@pytest.fixture
def ray_cli_auth(monkeypatch, tmp_path):
    # ray start requires a token on newer Ray versions and does not create one like ray.init().
    # Both the head and ray job submit must use the same token, independent of the user's Ray config.
    token_path = tmp_path / "ray_auth_token"
    token_path.touch(mode=0o600)
    token_path.write_text(secrets.token_hex(32), encoding="ascii")
    for variable in ("RAY_AUTH_TOKEN", "RAY_JOB_HEADERS", "RAY_ADDRESS", "RAY_API_SERVER_ADDRESS"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("RAY_AUTH_TOKEN_PATH", str(token_path))
    monkeypatch.setenv("RAY_AUTH_MODE", "token")


@contextmanager
def _ray_cli_cluster(env_vars=None, ddtrace_run=False):
    """Run a Ray cluster with optional environment variables."""
    # Ray's tmux debug options can launch daemons outside the test's process group.
    env = {key: value for key, value in os.environ.items() if not (key.startswith("RAY_") and key.endswith("_TMUX"))}
    base_env = {
        "DD_PATCH_MODULES": "ray:true,aiohttp:false,grpc:false,requests:false",
        # Keep partial ray.job flushes beyond the 30s job timeout so snapshots only see final spans.
        "DD_TRACE_EXPERIMENTAL_LONG_RUNNING_INITIAL_FLUSH_INTERVAL": "600",
    }
    if env_vars:
        base_env.update(env_vars)
    env.update(base_env)

    cmd = []
    if ddtrace_run:
        cmd.append("ddtrace-run")

    cmd.extend(
        [
            "ray",
            "start",
            "--head",
            "--block",
            "--port=0",
            "--num-cpus=1",
            "--num-gpus=0",
            "--object-store-memory=100000000",
            "--include-dashboard=true",
            "--dashboard-host=127.0.0.1",
            "--dashboard-port=8265",
        ]
    )
    if not ddtrace_run:
        cmd.append("--tracing-startup-hook=ddtrace.contrib.ray:setup_tracing")

    # Ray daemons can inherit these streams when RAY_LOG_TO_STDERR=1.
    with TemporaryDirectory() as output_dir:
        # Keep Ray's address file and session state separate from other clusters.
        cmd.append(f"--temp-dir={output_dir}")
        stdout_path = Path(output_dir) / "stdout"
        stderr_path = Path(output_dir) / "stderr"
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            process = subprocess.Popen(cmd, env=env, stdout=stdout, stderr=stderr, start_new_session=True)
        ready = False
        try:
            deadline = time.monotonic() + 30
            while process.poll() is None and time.monotonic() < deadline:
                # --block keeps the head alive. Ray publishes the address after startup.
                if (Path(output_dir) / "ray_current_cluster").is_file():
                    # Keep the existing dashboard readiness delay before job submission.
                    time.sleep(2)
                    if process.poll() is None:
                        ready = True
                        yield "http://127.0.0.1:8265"
                        return
                    break
                time.sleep(0.1)
            stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace")
            stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace")
            failure = "timed out during startup" if process.returncode is None else f"exited with {process.returncode}"
            raise RuntimeError(f"{cmd!r} {failure}. Stdout:\n{stdout_text}\nStderr:\n{stderr_text}")
        finally:
            _stop_ray_cli_cluster(process, ready)


def _stop_ray_cli_cluster(process, ready):
    if ready:
        # Let the head shut down its node before terminating the group. Older Ray
        # versions keep the watchdog for detached job entrypoints in this group.
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)

        # The head can exit before the dashboard workers and job watchdog.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
    terminate_process_group(process)


def _submit_and_wait_for_job(dashboard_url, job_script_name, metadata={"foo": "bar"}, timeout=30):
    """Submit a Ray job and wait for completion."""
    job_script = os.path.join(os.path.dirname(__file__), "jobs", job_script_name)
    submission_id = f"ddtrace-test-{secrets.token_hex(16)}"
    try:
        result = subprocess.run(
            [
                "ray",
                "job",
                "submit",
                f"--submission-id={submission_id}",
                f"--metadata-json={json.dumps(metadata)}",
                "--address",
                str(dashboard_url),
                "--",
                "python",
                job_script,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        # Killing the submit client does not cancel the detached Ray job.
        try:
            subprocess.run(
                ["ray", "job", "stop", "--address", str(dashboard_url), submission_id],
                capture_output=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass  # Preserve the submission timeout. The cluster is still torn down.
        raise

    assert result.returncode == 0, (
        f"Job failed with return code {result.returncode}. Stdout:\n{result.stdout}\nStderr:\n{result.stderr}"
    )
    return result.stdout, result.stderr


def test_ray_cli_cluster_cleans_up_and_reports_start_failure(monkeypatch):
    process = Mock(returncode=1)
    process.poll.return_value = 1
    stop = Mock()

    def popen(cmd, *, stdout, stderr, start_new_session, **kwargs):
        assert cmd[:2] == ["ray", "start"]
        assert "--block" in cmd
        assert start_new_session
        stdout.write(b"startup stdout")
        stderr.write(b"startup stderr")
        return process

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(f"{__name__}.terminate_process_group", stop)
    with pytest.raises(RuntimeError, match=r"(?s)startup stdout.*startup stderr"), _ray_cli_cluster():
        pytest.fail("Ray startup should have failed")
    stop.assert_called_once_with(process)


@pytest.mark.usefixtures("ray_cli_auth")
def test_ray_cli_cluster_leaves_occupied_port_listener_running(monkeypatch):
    # Exercise a real Ray startup failure without allowing global teardown to run.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        address = listener.getsockname()
        original_popen = subprocess.Popen

        def popen(cmd, *args, **kwargs):
            if cmd[:2] != ["ray", "start"]:
                pytest.fail(f"Unexpected command on startup failure: {cmd!r}")
            cmd = [f"--dashboard-port={address[1]}" if arg.startswith("--dashboard-port=") else arg for arg in cmd]
            # Ray otherwise treats a dashboard bind failure as optional.
            if "--include-dashboard=true" not in cmd:
                cmd.append("--include-dashboard=true")
            return original_popen(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", popen)
        with pytest.raises(RuntimeError, match="already occupied"), _ray_cli_cluster():
            pytest.fail("Ray should not start on an occupied port")
        with socket.create_connection(address, timeout=1):
            pass


class TestRayWithoutInit(TracerTestCase):
    """This test Class is used for two purposes:
    - Show a lack of observability when relying on automatic ray.init()
      see test_task_without_init and test_actor_without_init().
    - Give examples a real traces (because we create a real cluster)
    - Show some behavior of service naming: default one, using metadata
    """

    dashboard_url = None

    @pytest.fixture(autouse=True)
    def ray_cluster(self, snapshot, ray_cli_auth):
        with _ray_cli_cluster() as self.dashboard_url:
            yield

    @pytest.mark.snapshot(ignores=RAY_SNAPSHOT_IGNORES)
    def test_task_without_init(self):
        """The first submission triggers ray.init() so it is not traced
        Therefore the execution cannot be instrumented and we will see only
        the second submission in the snapshot

        The second remote function is fully executed
        """

        _submit_and_wait_for_job(self.dashboard_url, "task_without_init.py")

    @pytest.mark.snapshot(ignores=RAY_SNAPSHOT_IGNORES)
    def test_actor_without_init(self):
        """The creation of the actor triggers ray.init() so it cannot
        be instrumented
        """

        _submit_and_wait_for_job(self.dashboard_url, "actor_without_init.py")

    @pytest.mark.snapshot(ignores=RAY_SNAPSHOT_IGNORES)
    def test_job_name_specified(self):
        """Check that the service name is set when specifying job name in the metadata"""
        _submit_and_wait_for_job(self.dashboard_url, "service.py", metadata={"job_name": "my_model"})


@pytest.mark.usefixtures("ray_cli_auth")
@pytest.mark.snapshot(ignores=RAY_SNAPSHOT_IGNORES, wait_for_num_spans=6)
def test_service_name():
    """Test that DD_SERVICE environment variable is used as service name."""
    with _ray_cli_cluster(env_vars={"DD_SERVICE": "test"}, ddtrace_run=True) as dashboard_url:
        _submit_and_wait_for_job(dashboard_url, "service.py")


@pytest.mark.usefixtures("ray_cli_auth")
@pytest.mark.snapshot(ignores=RAY_SNAPSHOT_IGNORES, wait_for_num_spans=6)
def test_use_entrypoint_service_name():
    """Test that entrypoint can be used as service name when configured."""
    with _ray_cli_cluster(
        env_vars={
            "DD_SERVICE": "test",
            "DD_TRACE_RAY_USE_ENTRYPOINT_AS_SERVICE_NAME": "True",
        },
        ddtrace_run=True,
    ) as dashboard_url:
        _submit_and_wait_for_job(dashboard_url, "service.py")
