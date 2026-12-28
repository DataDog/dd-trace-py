import logging
import os
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from ddtrace.aiguard import AIGuardClient
from ddtrace.aiguard import Message
from ddtrace.aiguard._api_client import _agent_route
from ddtrace.aiguard._api_client import _AgentTransport
from ddtrace.aiguard._constants import AI_GUARD
from ddtrace.aiguard._initialization import load_ai_guard
from ddtrace.internal.native import ConnectionFailedError
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.threads import Thread
from ddtrace.internal.threads import original_Event
from tests.aiguard.utils import override_ai_guard_config
from tests.utils import override_global_config


@pytest.fixture
def pending_probe():
    """An application thread probing the Agent, blocked inside /info until released."""
    entered = original_Event()
    release = original_Event()
    workers = []

    def info(*, raise_on_404):
        entered.set()
        assert release.wait(5), "probe was not released"
        return {"endpoints": [AI_GUARD.AGENT_PROXY_ENDPOINT]}

    with (
        patch("ddtrace.internal.agent.info", side_effect=info) as mock_info,
        patch.object(agent_config, "trace_agent_url", "http://agent:8126"),
        patch.object(agent_config, "trace_agent_timeout_seconds", 5),
    ):
        prober = Thread(target=_agent_route.resolve, name="test.aiguard.prober")
        workers.append(prober)
        try:
            prober.start()
            assert entered.wait(5), "discovery did not start"
            yield release, mock_info, workers
        finally:
            release.set()
            for worker in workers:
                worker.join(5)


def test_evaluation_shares_pending_discovery(pending_probe, tracer):
    release, mock_info, workers = pending_probe
    waiting = original_Event()
    finished = original_Event()
    result = {}
    completed = _agent_route._pending
    original_wait = completed.wait

    def wait(timeout):
        waiting.set()
        return original_wait(timeout)

    def evaluate():
        try:
            client = AIGuardClient(transport=_AgentTransport())
            result["evaluation"] = client.evaluate([Message(role="user", content="hi")])
        except Exception as error:
            result["error"] = error
        finally:
            finished.set()

    with (
        patch.object(completed, "wait", side_effect=wait),
        patch("ddtrace.aiguard._api_client.HTTPConnection") as connection,
    ):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"data": {"attributes": {"action": "ALLOW", "tags": []}}}'
        response.getheader.return_value = None
        worker = Thread(target=evaluate, name="test.aiguard.evaluate")
        workers.append(worker)
        worker.start()
        assert waiting.wait(5), "evaluation did not wait for discovery"
        assert not finished.is_set()
        connection.assert_not_called()
        release.set()
        assert finished.wait(5), "evaluation did not finish"

    assert "error" not in result
    assert result["evaluation"]["action"] == "ALLOW"
    connection.assert_called_once()
    mock_info.assert_called_once_with(raise_on_404=True)


def test_pending_discovery_wait_is_bounded(pending_probe):
    _, mock_info, _ = pending_probe
    with patch.object(agent_config, "trace_agent_timeout_seconds", 0):
        base_url, reason = _agent_route.resolve()

    assert base_url is None
    assert "in progress" in reason
    mock_info.assert_called_once_with(raise_on_404=True)


@pytest.mark.parametrize("change", ["reset", "invalidate"])
def test_state_change_wakes_waiters_and_discards_late_probe(pending_probe, change):
    release, _, workers = pending_probe
    waiting = original_Event()
    finished = original_Event()
    results = []
    completed = _agent_route._pending
    original_wait = completed.wait

    def wait(timeout):
        waiting.set()
        return original_wait(timeout)

    def resolve():
        results.append(_agent_route.resolve())
        finished.set()

    with patch.object(completed, "wait", side_effect=wait):
        worker = Thread(target=resolve, name="test.aiguard.resolve")
        workers.append(worker)
        worker.start()
        assert waiting.wait(5), "caller did not wait for discovery"
        if change == "reset":
            _agent_route.reset()
        else:
            _agent_route.invalidate("route invalidated")
        assert finished.wait(5), "state change did not wake the caller"

    assert results[0][0] is None
    release.set()
    workers[0].join(5)
    assert _agent_route._base_url is None


def test_keyless_setup_starts_no_discovery():
    """Installing AI Guard sends nothing to the Agent: the first evaluation discovers the route."""
    with (
        override_global_config(dict(_dd_api_key="", _dd_app_key="")),
        override_ai_guard_config(dict(_ai_guard_enabled=True)),
        patch("ddtrace.aiguard._initialization._AI_GUARD_TO_BE_LOADED", True),
        patch("ddtrace.aiguard._listener._openai_listen") as openai_listen,
        patch("ddtrace.aiguard._listener._anthropic_listen"),
        patch("ddtrace.aiguard._listener._langchain_listen"),
        patch("ddtrace.aiguard._listener.core.on"),
        patch("ddtrace.internal.agent.info", return_value={"endpoints": [AI_GUARD.AGENT_PROXY_ENDPOINT]}) as info,
        patch.object(agent_config, "trace_agent_url", "http://agent:8126"),
    ):
        load_ai_guard()
        info.assert_not_called()
        client = openai_listen.call_args.args[0]
        assert client._transport.resolve_base_url() == "http://agent:8126"
    info.assert_called_once_with(raise_on_404=True)


@pytest.mark.parametrize("failure", [None, ConnectionFailedError("Agent unavailable")])
def test_transient_discovery_failure_is_retried_by_next_evaluation(failure):
    with (
        patch(
            "ddtrace.internal.agent.info", side_effect=[failure, {"endpoints": [AI_GUARD.AGENT_PROXY_ENDPOINT]}]
        ) as mock_info,
        patch.object(agent_config, "trace_agent_url", "http://agent:8126"),
    ):
        base_url, reason = _agent_route.resolve()
        assert base_url is None
        assert "could not be read" in reason
        assert _agent_route.resolve() == ("http://agent:8126", "")

    assert mock_info.call_count == 2


def test_discovery_failure_logs_no_agent_url(caplog):
    secret_url = "http://user:s3cret-token@agent:8126"
    with (
        caplog.at_level(logging.DEBUG, logger="ddtrace.aiguard._api_client"),
        patch("ddtrace.internal.agent.info", side_effect=ConnectionFailedError(f"cannot reach {secret_url}")),
        patch.object(agent_config, "trace_agent_url", secret_url),
    ):
        assert _agent_route.resolve()[0] is None

    assert "Could not read the Agent /info endpoint (ConnectionFailedError)" in caplog.text
    assert "s3cret-token" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize("status, expected_probes", [(404, 1), (503, 2)])
def test_only_confirmed_unsupported_info_is_throttled(status, expected_probes):
    response = Mock(status=status, reason="Agent unavailable")
    with patch("ddtrace.internal.agent._request_info", return_value=(response, b"")) as request_info:
        assert _agent_route.resolve()[0] is None
        assert _agent_route.resolve()[0] is None

    assert request_info.call_count == expected_probes


class _Cancelled(BaseException):
    """Stands in for gevent.Timeout or KeyboardInterrupt interrupting the probe."""


def test_cancelled_probe_does_not_stick_discovery():
    with (
        patch(
            "ddtrace.internal.agent.info", side_effect=[_Cancelled(), {"endpoints": [AI_GUARD.AGENT_PROXY_ENDPOINT]}]
        ) as mock_info,
        patch.object(agent_config, "trace_agent_url", "http://agent:8126"),
    ):
        with pytest.raises(_Cancelled):
            _agent_route.resolve()
        assert _agent_route._pending is None
        assert _agent_route.resolve() == ("http://agent:8126", "")

    assert mock_info.call_count == 2


@pytest.mark.subprocess()
@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")
def test_fork_during_a_probe_starts_the_child_over():
    import os
    import signal
    import threading
    import time
    from unittest.mock import patch
    import warnings

    from ddtrace.aiguard._api_client import _agent_route
    from ddtrace.aiguard._constants import AI_GUARD
    from ddtrace.internal.settings._agent import config as agent_config
    from ddtrace.internal.threads import original_Event

    entered = original_Event()
    release = original_Event()

    def blocked_info(*, raise_on_404):
        entered.set()
        assert release.wait(5), "probe was not released"
        return {"endpoints": []}

    with patch("ddtrace.internal.agent.info", side_effect=blocked_info):
        # An application thread, as in production: ddtrace joins its own threads before forking.
        prober = threading.Thread(target=_agent_route.resolve, name="test.aiguard.prober")
        prober.start()
        assert entered.wait(5), "discovery did not start"
        pending = _agent_route._pending
        assert pending is not None

        # Fork while the pending Event's internal lock is held, as when another thread is inside
        # set() or wait(): signaling that inherited Event in the child would never return.
        pending._cond.acquire()
        try:
            # Python 3.12+ warns about forking while threads are running.
            with warnings.catch_warnings(record=True):
                pid = os.fork()
            if pid == 0:
                with (
                    patch("ddtrace.internal.agent.info", return_value={"endpoints": [AI_GUARD.AGENT_PROXY_ENDPOINT]}),
                    patch.object(agent_config, "trace_agent_url", "http://agent:8126"),
                ):
                    ok = _agent_route._pending is None and _agent_route.resolve()[0] == "http://agent:8126"
                os._exit(0 if ok else 1)
        finally:
            pending._cond.release()

        release.set()
        prober.join(5)

    deadline = time.monotonic() + 10
    while (waited := os.waitpid(pid, os.WNOHANG))[0] == 0 and time.monotonic() < deadline:
        time.sleep(0.05)
    if waited[0] == 0:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        raise AssertionError("the forked child hung in the after-fork hook")
    assert os.waitstatus_to_exitcode(waited[1]) == 0


@pytest.mark.subprocess()
@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")
def test_child_rechecks_route_instead_of_inheriting_absence():
    import os
    from unittest.mock import patch
    import warnings

    from ddtrace.aiguard._api_client import _agent_route
    from ddtrace.aiguard._constants import AI_GUARD
    from ddtrace.internal.settings._agent import config as agent_config

    with patch("ddtrace.internal.agent.info", return_value={"endpoints": []}):
        assert _agent_route.resolve()[0] is None

    # Python 3.12+ warns about forking while tracer background threads are running.
    with warnings.catch_warnings(record=True):
        pid = os.fork()
    if pid == 0:
        with (
            patch("ddtrace.internal.agent.info", return_value={"endpoints": [AI_GUARD.AGENT_PROXY_ENDPOINT]}),
            patch.object(agent_config, "trace_agent_url", "http://agent:8126"),
        ):
            base_url, _ = _agent_route.resolve()
        os._exit(0 if base_url == "http://agent:8126" else 1)

    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
