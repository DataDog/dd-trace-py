"""End-to-end tests for the native (libdatadog) Remote Config client.

These exercise the real flow — the native fetcher talking HTTP to a mock agent,
parsing the agent's ``/v0.7/config`` response, and dispatching the diffed changes
to Python product callbacks — plus the cross-process broadcast path (origin
publishes a snapshot to shared memory; a forked child consumes it via the native
reader). The TUF parsing/reconciliation itself is unit-tested in libdatadog's
Rust crate; here we validate the Python integration and the SHM/fork wiring.
"""

import base64
import contextlib
import copy
import hashlib
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
import json
import os
import threading
import time

import pytest

from ddtrace.internal.native import RemoteConfigCapabilities
from ddtrace.internal.native import RemoteConfigProduct
from ddtrace.internal.remoteconfig import Payload
from ddtrace.internal.remoteconfig import RCCallback
from ddtrace.internal.remoteconfig.client import RemoteConfigClient


HERE = os.path.dirname(__file__)
RESPONSES = json.load(open(os.path.join(HERE, "rc_mocked_responses_asm_features.json")))

BASE_PATH = "datadog/2/ASM_FEATURES/ASM_FEATURES-base/config"
SECOND_PATH = "datadog/2/ASM_FEATURES/ASM_FEATURES-second/config"
THIRD_PATH = "datadog/2/ASM_FEATURES/ASM_FEATURES-third/config"


class _Sink(RCCallback):
    def __init__(self):
        self.batches = []

    def __call__(self, payloads):
        self.batches.append(list(payloads))

    @property
    def last(self):
        return self.batches[-1] if self.batches else []


class _MockAgent:
    """Serves a queue of ``/v0.7/config`` responses (one per POST)."""

    def __init__(self, responses):
        self._responses = list(responses)
        self._idx = 0
        self.requests = []

        agent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def _send(self, payload: bytes):
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self._send(json.dumps({"endpoints": ["/v0.7/config"]}).encode())

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                agent.requests.append(json.loads(self.rfile.read(length) or b"{}"))
                # Hold at the last response once exhausted.
                idx = min(agent._idx, len(agent._responses) - 1)
                agent._idx += 1
                self._send(json.dumps(agent._responses[idx]).encode())

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_a):
        self._server.shutdown()
        self._server.server_close()


def _client(agent_url, product=RemoteConfigProduct.AsmFeatures):
    client = RemoteConfigClient()
    client.agent_url = agent_url
    sink = _Sink()
    client.register_callback(product, sink)
    client.enable_product(product)
    return client, sink


def test_apply_configuration():
    # responses[1] assigns the ASM_FEATURES base config.
    with _MockAgent([RESPONSES[1]]) as agent:
        client, sink = _client(agent.url)
        assert client.request() is True

    payloads = sink.last
    assert len(payloads) == 1
    assert payloads[0].metadata.product_name == "ASM_FEATURES"
    assert payloads[0].path == BASE_PATH
    assert payloads[0].content == {"asm": {"enabled": True}}


def test_remove_configuration():
    # responses[1] adds the base config; responses[3] (client_configs=None,
    # higher targets version) removes it -> the callback observes content=None.
    with _MockAgent([RESPONSES[1], RESPONSES[3]]) as agent:
        client, sink = _client(agent.url)
        assert client.request() is True  # apply
        assert client.request() is True  # remove

    assert [p.path for p in sink.batches[0]] == [BASE_PATH]
    removals = [p for p in sink.batches[-1] if p.content is None]
    assert any(p.path == BASE_PATH for p in removals), "base config should be removed (content None)"


def test_multiple_configs():
    # responses[4] assigns base + second.
    with _MockAgent([RESPONSES[4]]) as agent:
        client, sink = _client(agent.url)
        assert client.request() is True

    paths = sorted(p.path for p in sink.last)
    assert paths == sorted([BASE_PATH, SECOND_PATH])


def test_no_delta_on_unchanged_repoll():
    with _MockAgent([RESPONSES[1]]) as agent:
        client, sink = _client(agent.url)
        assert client.request() is True  # apply -> 1 payload
        assert client.request() is True  # same version cached -> no new payloads

    # Only the applying poll invokes the product callback; the unchanged re-poll
    # yields no delta, so __call__ is not invoked again (with an empty batch).
    assert len(sink.batches) == 1
    assert len(sink.batches[0]) == 1


def test_new_native_client_removes_configs_missing_from_its_first_poll():
    # A rebuilt native client (e.g. when switching to the intake) starts with no
    # state, so its first poll carries additions only. Configs applied through
    # the previous client that it no longer reports must still be removed.
    with _MockAgent([RESPONSES[4]]) as agent:
        client, sink = _client(agent.url)
        assert client.request() is True
    assert sorted(p.path for p in sink.last) == sorted([BASE_PATH, SECOND_PATH])

    with _MockAgent([RESPONSES[1]]) as agent:
        client._native = None
        client.agent_url = agent.url
        assert client.request() is True
        assert [(p.path, p.content is None) for p in sink.last] == [(SECOND_PATH, True), (BASE_PATH, False)]

        assert client.request() is True

    # Only the first delivery of a new client is reconciled.
    assert len(sink.batches) == 2


def test_new_native_client_keeps_configs_on_empty_first_reply():
    # An empty reply means that nothing changed, not that there are no configs,
    # so it must not reconcile the configs applied through the previous client.
    with _MockAgent([RESPONSES[1]]) as agent:
        client, sink = _client(agent.url)
        assert client.request() is True
    assert [p.path for p in sink.last] == [BASE_PATH]

    with _MockAgent([{}, RESPONSES[1]]) as agent:
        client._native = None
        client.agent_url = agent.url
        assert client.request() is True
        assert len(sink.batches) == 1
        assert BASE_PATH in client._applied

        # The first reply with content is still reconciled.
        assert client.request() is True
    assert [(p.path, p.content is None) for p in sink.last] == [(BASE_PATH, False)]


def test_new_native_client_keeps_configs_with_malformed_content():
    # A config that a rebuilt client reports with invalid content is still
    # there, so the last valid one is kept, like on any other update.
    with _MockAgent([RESPONSES[1]]) as agent:
        client, sink = _client(agent.url)
        assert client.request() is True
    assert [p.path for p in sink.last] == [BASE_PATH]

    with _MockAgent([_malformed_response()]) as agent:
        client._native = None
        client.agent_url = agent.url
        assert client.request() is True

    assert all(p.path != BASE_PATH for batch in sink.batches[1:] for p in batch)
    assert BASE_PATH in client._applied


def test_native_poll_returns_a_list_when_nothing_changed():
    # Test harnesses outside this repository drive the native client directly
    # and iterate over what poll() returns, so it must stay a list even when
    # the agent replies that nothing changed. fetch() is the one returning None.
    with _MockAgent([{}, RESPONSES[1], {}]) as agent:
        client, sink = _client(agent.url)
        native = client.ensure_native()
        products = list(client._enabled_products)

        assert native.poll(products, []) == []

        changes = native.poll(products, [])
        client._dispatch_to_products(client._build_payloads(changes))
        assert [change.path for change in changes] == [BASE_PATH]
        assert [p.path for p in sink.last] == [BASE_PATH]

        assert native.fetch(products, []) is None


def test_enabled_products_reported_to_agent():
    with _MockAgent([RESPONSES[1]]) as agent:
        client, _ = _client(agent.url)
        client.request()

    assert agent.requests, "agent received no request"
    products = agent.requests[0]["client"]["products"]
    assert "ASM_FEATURES" in products


def test_capabilities_reported_to_agent():
    # Capabilities are passed as native RemoteConfigCapabilities enum values (no
    # Python-side bit mask) and encoded natively into the request.
    with _MockAgent([RESPONSES[1]]) as agent:
        client, _ = _client(agent.url)
        client.add_capabilities([RemoteConfigCapabilities.AsmActivation, RemoteConfigCapabilities.LlmObsActivation])
        client.request()

    caps = bytes(agent.requests[0]["client"]["capabilities"])
    expected = (
        (1 << int(RemoteConfigCapabilities.AsmActivation)) | (1 << int(RemoteConfigCapabilities.LlmObsActivation))
    ).to_bytes(7, "big")
    assert caps == expected


def test_update_capabilities_replaces_within_mask():
    # update_capabilities replaces the bits within `mask` with the given subset,
    # so it can *clear* previously-advertised capabilities (unlike add_capabilities)
    # while leaving capabilities outside the mask untouched.
    with _MockAgent([RESPONSES[1], RESPONSES[1]]) as agent:
        client, _ = _client(agent.url)
        client.add_capabilities([RemoteConfigCapabilities.LlmObsActivation])
        mask = [RemoteConfigCapabilities.AsmActivation, RemoteConfigCapabilities.AsmIpBlocking]
        client.update_capabilities(mask, [RemoteConfigCapabilities.AsmActivation])
        client.request()

        # Now deactivate: clear the ASM bits within the same mask.
        client.update_capabilities(mask, [])
        client.request()

    first = int.from_bytes(bytes(agent.requests[0]["client"]["capabilities"]), "big")
    assert first & (1 << int(RemoteConfigCapabilities.AsmActivation))  # set within mask
    assert first & (1 << int(RemoteConfigCapabilities.LlmObsActivation))  # untouched, outside mask
    assert not first & (1 << int(RemoteConfigCapabilities.AsmIpBlocking))  # in mask but not active

    second = int.from_bytes(bytes(agent.requests[1]["client"]["capabilities"]), "big")
    assert not second & (1 << int(RemoteConfigCapabilities.AsmActivation))  # cleared
    assert second & (1 << int(RemoteConfigCapabilities.LlmObsActivation))  # still untouched


def _config_state(agent, request_index, config_id="ASM_FEATURES-base"):
    """Extract a config's reported apply state from a captured outbound request.

    ``config_states`` are built from the previous poll's applied set, so they
    first appear on the poll *after* the config was received.
    """
    state = agent.requests[request_index]["client"].get("state") or {}
    for cs in state.get("config_states") or []:
        if cs["id"] == config_id:
            return cs
    return None


def _malformed_response():
    """A response whose target file is hash-valid but not valid JSON.

    Content integrity (base64 + sha256) is verified in libdatadog, so the hash
    in the signed targets must match; TUF signatures are not verified against a
    trusted agent, so patching the targets blob in place is sufficient.
    """
    resp = copy.deepcopy(RESPONSES[1])
    content = b"this-is-not-json{{{"
    resp["target_files"][0]["raw"] = base64.b64encode(content).decode()
    targets = json.loads(base64.b64decode(resp["targets"]))
    entry = targets["signed"]["targets"][BASE_PATH]
    entry["hashes"]["sha256"] = hashlib.sha256(content).hexdigest()
    entry["length"] = len(content)
    resp["targets"] = base64.b64encode(json.dumps(targets).encode()).decode()
    return resp


def test_apply_state_acknowledged_reported_to_agent():
    # A config is reported to the agent as ACKNOWLEDGED (apply_state=2) only
    # after it has been applied. Apply is synchronous in the polling process, so
    # by the poll that reports the state the product callback has already run.
    # See PR #18750 (acknowledge only after the product applies the config).
    with _MockAgent([RESPONSES[1]]) as agent:  # holds at the last response when exhausted
        client, sink = _client(agent.url)
        assert client.request() is True  # poll 1: receive + apply base config
        assert client.request() is True  # poll 2: report applied state to the agent

    # Poll 1 carried no config_states yet (nothing applied); poll 2 reports it.
    assert _config_state(agent, 0) is None
    applied = _config_state(agent, 1)
    assert applied is not None and applied["apply_state"] == 2, agent.requests[1]
    assert not applied.get("apply_error")


def test_apply_state_acknowledged_even_when_callback_raises():
    # A delivered config is acknowledged (apply_state=2) regardless of whether
    # the product callback raised: the failure is surfaced via the product's own
    # telemetry, not by leaving the config un-acknowledged. Malformed content is
    # the only case reported as errored (see next test). Per PR #18750.
    class _RaisingSink(RCCallback):
        def __call__(self, payloads):
            raise RuntimeError("callback boom")

    with _MockAgent([RESPONSES[1]]) as agent:
        client = RemoteConfigClient()
        client.agent_url = agent.url
        client.register_callback(RemoteConfigProduct.AsmFeatures, _RaisingSink())
        client.enable_product(RemoteConfigProduct.AsmFeatures)
        assert client.request() is True  # callback raises but is contained
        assert client.request() is True

    applied = _config_state(agent, 1)
    assert applied is not None and applied["apply_state"] == 2, agent.requests[1]


def test_apply_state_error_reported_for_malformed_content():
    # A hash-valid config whose content is not valid JSON cannot be deserialized;
    # it is the one case reported to the agent as ERROR (apply_state=3) with an
    # apply_error, and it is never dispatched to the product callback. Per PR #18750.
    with _MockAgent([_malformed_response()]) as agent:
        client, sink = _client(agent.url)
        assert client.request() is True
        assert client.request() is True

    errored = _config_state(agent, 1)
    assert errored is not None and errored["apply_state"] == 3, agent.requests[1]
    assert errored.get("apply_error")
    # The malformed config is never handed to the product callback.
    assert sink.batches == [] or all(p.path != BASE_PATH for b in sink.batches for p in b)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_fork_broadcast():
    # Origin applies the config and publishes the snapshot to shared memory; a
    # forked child consumes it via the native reader without contacting the agent.
    with _MockAgent([RESPONSES[1]]) as agent:
        client, _ = _client(agent.url)
        client.enable_shared_memory()
        assert client.request() is True

        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:  # child
            os.close(read_fd)
            try:
                sink = _Sink()
                client._product_callbacks[RemoteConfigProduct.AsmFeatures] = sink
                reader = client.make_reader()
                client.dispatch_native_changes(reader.read(client.enabled_product_names()))
                got = sink.last
                msg = "%d|%s|%s" % (
                    len(got),
                    got[0].path if got else "",
                    json.dumps(got[0].content) if got else "",
                )
                os.write(write_fd, msg.encode())
            finally:
                os.close(write_fd)
                os._exit(0)

        os.close(write_fd)
        out = os.read(read_fd, 4096).decode()
        os.close(read_fd)
        os.waitpid(pid, 0)

    count, path, content = out.split("|", 2)
    assert count == "1"
    assert path == BASE_PATH
    assert json.loads(content) == {"asm": {"enabled": True}}


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_fork_removes_configs_deleted_before_first_read():
    # The child inherits the callback state of the origin, but its reader starts
    # from scratch and reports the active configs as additions only. A config
    # the origin removed after the fork, but before the child's first read, must
    # still be removed in the child.
    with _MockAgent([RESPONSES[4], RESPONSES[5]]) as agent:
        client, _ = _client(agent.url)
        client.enable_shared_memory()
        assert client.request() is True  # base + second

        go_read, go_write = os.pipe()
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:  # child
            os.close(go_write)
            os.close(read_fd)
            try:
                os.read(go_read, 1)
                sink = _Sink()
                client._product_callbacks[RemoteConfigProduct.AsmFeatures] = sink
                reader = client.make_reader()
                client.dispatch_native_changes(reader.read(client.enabled_product_names()))
                msg = ",".join("%s:%d" % (p.path, p.content is None) for p in sink.last)
                os.write(write_fd, msg.encode())
            finally:
                os.close(write_fd)
                os._exit(0)

        os.close(go_read)
        os.close(write_fd)
        assert client.request() is True  # base + third: second removed after the fork
        os.write(go_write, b"x")
        os.close(go_write)
        out = os.read(read_fd, 4096).decode()
        os.close(read_fd)
        os.waitpid(pid, 0)

    removals, additions = [], []
    for entry in out.split(","):
        path, removed = entry.rsplit(":", 1)
        (removals if removed == "1" else additions).append(path)
    assert removals == [SECOND_PATH]
    assert sorted(additions) == sorted([BASE_PATH, THIRD_PATH])
    # Removals are delivered first.
    assert out.startswith(SECOND_PATH)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_fork_removes_configs_deleted_while_product_disabled():
    # The child's first read withholds the configs of a disabled product, so it
    # cannot tell which of them were removed. That must be settled once the
    # product is enabled, or a config removed meanwhile would stay applied.
    with _MockAgent([RESPONSES[4], RESPONSES[5]]) as agent:
        client, _ = _client(agent.url)
        client.enable_shared_memory()
        assert client.request() is True  # base + second

        go_read, go_write = os.pipe()
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:  # child
            os.close(go_write)
            os.close(read_fd)
            try:
                os.read(go_read, 1)
                sink = _Sink()
                client._product_callbacks[RemoteConfigProduct.AsmFeatures] = sink
                client.disable_product(RemoteConfigProduct.AsmFeatures)
                reader = client.make_reader()
                client.dispatch_native_changes(reader.read(client.enabled_product_names()))
                client.enable_product(RemoteConfigProduct.AsmFeatures)
                client.dispatch_native_changes(reader.read(client.enabled_product_names()))
                msg = ",".join("%s:%d" % (p.path, p.content is None) for p in sink.last)
                os.write(write_fd, msg.encode())
            finally:
                os.close(write_fd)
                os._exit(0)

        os.close(go_read)
        os.close(write_fd)
        assert client.request() is True  # base + third: second removed after the fork
        os.write(go_write, b"x")
        os.close(go_write)
        out = os.read(read_fd, 4096).decode()
        os.close(read_fd)
        os.waitpid(pid, 0)

    removals, additions = [], []
    for entry in out.split(","):
        path, removed = entry.rsplit(":", 1)
        (removals if removed == "1" else additions).append(path)
    assert removals == [SECOND_PATH]
    assert sorted(additions) == sorted([BASE_PATH, THIRD_PATH])


def test_reader_changes_reconciled_against_products_they_were_read_for():
    # A product enabled after a read but before its changes are dispatched has
    # its configs missing from them. They must not be taken for removals.
    with _MockAgent([RESPONSES[4]]) as agent:
        client, sink = _client(agent.url)
        client.enable_shared_memory()
        assert client.request() is True  # base + second

    reader = client.make_reader()
    client.dispatch_native_changes(reader.read([]), [])
    assert all(p.content is not None for batch in sink.batches for p in batch)

    names = client.enabled_product_names()
    client.dispatch_native_changes(reader.read(names), names)
    assert sorted((p.path, p.content is None) for p in sink.last) == [(BASE_PATH, False), (SECOND_PATH, False)]


def test_failed_reader_read_is_not_reconciled():
    # A reader that cannot read a consistent snapshot (e.g. during a compaction)
    # returns None, which must not pass for a snapshot without any config.
    with _MockAgent([RESPONSES[4]]) as agent:
        client, sink = _client(agent.url)
        client.enable_shared_memory()
        assert client.request() is True  # base + second

    reader = client.make_reader()
    names = client.enabled_product_names()
    client.dispatch_native_changes(None, names)
    assert all(p.content is not None for batch in sink.batches for p in batch)

    client.dispatch_native_changes(reader.read(names), names)
    assert sorted((p.path, p.content is None) for p in sink.last) == [(BASE_PATH, False), (SECOND_PATH, False)]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_fork_of_fork_broadcast():
    # A grandchild (a fork of an already-forked consumer) must still receive the
    # full active snapshot. The intermediate child consumed the snapshot into its
    # reader's diff memo and took the SHM handles from the native client, so the
    # grandchild can neither re-take the handles nor rely on a fresh diff:
    # make_reader() must reuse the inherited reader and reset its memo.
    with _MockAgent([RESPONSES[1]]) as agent:
        client, _ = _client(agent.url)
        client.enable_shared_memory()
        assert client.request() is True

        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:  # intermediate child
            os.close(read_fd)
            try:
                # Consume the snapshot here first: this populates the reader's
                # diff memo and takes the SHM handles, so without a reset the
                # grandchild would observe no delta.
                reader = client.make_reader()
                reader.read(client.enabled_product_names())

                cpid = os.fork()
                if cpid == 0:  # grandchild
                    sink = _Sink()
                    client._product_callbacks[RemoteConfigProduct.AsmFeatures] = sink
                    # Reuses the inherited reader (handles already gone) and resets it.
                    greader = client.make_reader()
                    client.dispatch_native_changes(greader.read(client.enabled_product_names()))
                    got = sink.last
                    msg = "%d|%s|%s" % (
                        len(got),
                        got[0].path if got else "",
                        json.dumps(got[0].content) if got else "",
                    )
                    os.write(write_fd, msg.encode())
                    os._exit(0)
                os.waitpid(cpid, 0)
            finally:
                os.close(write_fd)
                os._exit(0)

        os.close(write_fd)
        out = os.read(read_fd, 4096).decode()
        os.close(read_fd)
        os.waitpid(pid, 0)

    count, path, content = out.split("|", 2)
    assert count == "1", "grandchild must receive the full snapshot, not an empty delta"
    assert path == BASE_PATH
    assert json.loads(content) == {"asm": {"enabled": True}}


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
def test_child_subscriber_does_not_delay_fork():
    # Regression test for #21388: the before-fork hook stops and joins the child
    # subscriber's thread. If the subscriber waited for changes inside its target
    # rather than in the PeriodicThread's interruptible wait, every fork from a
    # forked worker (e.g. a uvloop subprocess spawn) would stall until that wait
    # timed out, i.e. half the poll interval.
    from ddtrace.internal.remoteconfig._subscribers import RemoteConfigSubscriber
    from tests.utils import override_global_config

    with _MockAgent([RESPONSES[1]]) as agent, override_global_config(dict(_remote_config_poll_interval=20.0)):
        client, _ = _client(agent.url)
        client.enable_shared_memory()
        assert client.request() is True

        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:  # child
            os.close(read_fd)
            try:
                dispatched = threading.Event()

                def dispatch(records, enabled):
                    client.dispatch_native_changes(records, enabled)
                    dispatched.set()

                client._product_callbacks[RemoteConfigProduct.AsmFeatures] = _Sink()
                subscriber = RemoteConfigSubscriber(
                    client.make_reader(), dispatch, "test", client.enabled_product_names
                )
                subscriber.start()
                try:
                    assert dispatched.wait(5.0)

                    start = time.monotonic()
                    cpid = os.fork()
                    if cpid == 0:  # grandchild
                        os._exit(0)
                    elapsed = time.monotonic() - start
                    os.waitpid(cpid, 0)
                finally:
                    subscriber.stop()
                    subscriber.join()
                os.write(write_fd, ("%f" % elapsed).encode())
            finally:
                os.close(write_fd)
                os._exit(0)

        os.close(write_fd)
        out = os.read(read_fd, 4096).decode()
        os.close(read_fd)
        os.waitpid(pid, 0)

    assert out, "child did not report the fork duration"
    # Before the fix, the fork waited for the subscriber's 10s blocking wait.
    assert float(out) < 2.0


def test_poller_runs_periodic_every_cycle_even_when_fetch_fails():
    # Product periodic() housekeeping must run every poller cycle regardless of
    # fetch outcome, so stale-state timeouts (e.g. tracer-flare expiry, DI
    # status) keep firing while the agent is down. Regression guard: periodic()
    # used to run only after a successful fetch, inside _dispatch_to_products.
    from ddtrace.internal.remoteconfig.worker import RemoteConfigPoller

    ticks = []

    class _PeriodicSink(_Sink):
        def periodic(self):
            ticks.append(1)

    poller = RemoteConfigPoller()
    poller._client._product_callbacks[RemoteConfigProduct.AsmFeatures] = _PeriodicSink()
    # Simulate agent-down / failed fetch: the state machine dispatches nothing.
    poller._state = lambda: None

    poller.periodic()
    poller.periodic()

    assert ticks == [1, 1]


class PanicException(BaseException):
    """Stands in for pyo3_runtime.PanicException, the BaseException a Rust panic raises."""


# is_panic_exception matches on the module and class name of pyo3_runtime.PanicException.
PanicException.__module__ = "pyo3_runtime"


def test_poller_thread_survives_a_panic():
    # The periodic thread ends for good when its target raises. A Rust panic is
    # not an Exception, so it used to get past every handler in the poller and
    # end the thread: the process then kept every configuration it had applied,
    # including probes removed afterwards, until it restarted.
    from ddtrace.internal.remoteconfig.worker import RemoteConfigPoller

    polls = []
    polled_again = threading.Event()

    def poll():
        polls.append(None)
        if len(polls) == 1:
            raise PanicException("simulated panic in the native fetch")
        polled_again.set()

    poller = RemoteConfigPoller()
    poller._client._enabled_products.add(RemoteConfigProduct.AsmFeatures)
    poller._state = poll
    poller.interval = poller._poll_interval = 0.01

    poller.start()
    try:
        assert polled_again.wait(timeout=5), "the poller thread did not survive the panic"
    finally:
        poller.stop()
        poller.join()


def test_poller_propagates_non_recoverable_base_exceptions():
    from ddtrace.internal.remoteconfig.worker import RemoteConfigPoller

    def poll():
        raise SystemExit(1)

    poller = RemoteConfigPoller()
    poller._client._enabled_products.add(RemoteConfigProduct.AsmFeatures)
    poller._state = poll

    with pytest.raises(SystemExit):
        poller.periodic()


def test_request_reports_a_panic_in_the_native_fetch_as_a_failure(monkeypatch):
    class _PanickingNative:
        def fetch(self, products, extra_services):
            raise PanicException("simulated panic in the native fetch")

    client = RemoteConfigClient()
    client.enable_product(RemoteConfigProduct.AsmFeatures)
    monkeypatch.setattr(client, "ensure_native", _PanickingNative)

    assert client.request() is False


def test_a_panic_in_one_product_does_not_cost_the_others_their_payloads():
    # The changes of a fetch are not delivered again, so a product that panics
    # must not take the payloads of the products after it down with it.
    class _PanickingSink(_Sink):
        def __call__(self, payloads):
            raise PanicException("simulated panic in a product callback")

        def periodic(self):
            raise PanicException("simulated panic in a product periodic")

    client = RemoteConfigClient()
    sink = _Sink()
    client.register_callback(RemoteConfigProduct.AsmFeatures, _PanickingSink())
    client.register_callback(RemoteConfigProduct.ApmTracing, sink)
    payload = Payload(None, "datadog/2/APM_TRACING/config/config", {})

    client.run_periodic()
    client._dispatch_payloads({RemoteConfigProduct.AsmFeatures: [payload], RemoteConfigProduct.ApmTracing: [payload]})

    assert sink.batches == [[payload]]


def test_child_subscriber_survives_a_panic():
    from ddtrace.internal.remoteconfig._subscribers import RemoteConfigSubscriber

    class _PanickingReader:
        def read(self, enabled):
            raise PanicException("simulated panic in the native reader")

    subscriber = RemoteConfigSubscriber(_PanickingReader(), lambda records, enabled: None, "test", lambda: [])

    # Raising here would end the subscriber thread.
    subscriber.periodic()


def test_enable_builds_native_runtime_before_registering_fork_hook(monkeypatch):
    # The native client + shared Tokio runtime must be constructed at enable(),
    # BEFORE the _before_fork hook is registered. Otherwise the runtime registers
    # its own before_fork/after_fork hooks lazily inside _before_fork — after
    # forksafe has snapshotted the before-fork registry — so a child forked
    # before the first poll runs after_fork_child with no matching before_fork
    # and inherits an unusable runtime.
    from ddtrace.internal.remoteconfig import worker as worker_mod
    from tests.utils import override_global_config

    poller = worker_mod.RemoteConfigPoller()
    order = []
    monkeypatch.setattr(poller._client, "ensure_native", lambda: order.append("native"))
    monkeypatch.setattr(poller, "start", lambda: order.append("start"))
    monkeypatch.setattr(worker_mod.forksafe, "register_before_fork", lambda hook: order.append("before_fork"))

    with override_global_config(dict(_remote_config_enabled=True)):
        assert poller.enable() is True

    assert order == ["native", "before_fork", "start"], order


def test_poller_skips_requests_without_enabled_products():
    from ddtrace.internal.remoteconfig.worker import RemoteConfigPoller

    requests = []
    poller = RemoteConfigPoller()
    poller._state = lambda: requests.append(1)

    poller.periodic()
    assert requests == []

    poller.enable_product(RemoteConfigProduct.AsmFeatures)
    poller._products_enabled_at -= poller._PRODUCT_COLLECTION_WINDOW
    poller.periodic()
    assert requests == [1]


def test_product_enablements_are_collected_into_one_request():
    from ddtrace.internal.remoteconfig.worker import RemoteConfigPoller

    poller = RemoteConfigPoller()
    window = poller._PRODUCT_COLLECTION_WINDOW
    requests = []
    poller._state = lambda: requests.append(set(poller._client._enabled_products))

    burst = {RemoteConfigProduct.AgentConfig, RemoteConfigProduct.AsmFeatures, RemoteConfigProduct.ApmTracing}
    for product in burst:
        poller.enable_product(product)

    # While products are being enabled, the poller comes back when the window
    # closes rather than requesting them.
    poller.periodic()
    assert requests == []
    assert 0 < poller.interval <= window

    poller._products_enabled_at -= window
    poller.periodic()
    assert requests == [burst]
    assert poller.interval == poller._poll_interval

    # A wake-up with no new product, like the ones caused by the products
    # enabled while collecting, does not repeat the request, and neither does
    # enabling a product that is already enabled.
    poller.periodic()
    poller.enable_product(RemoteConfigProduct.AsmFeatures)
    poller.periodic()
    assert requests == [burst]

    # The regular poll does.
    poller._last_request -= poller._poll_interval
    poller.periodic()
    assert requests == [burst] * 2


def test_remoteconfig_product_start_failure_disables_the_poller(monkeypatch):
    # The product manager only marks a product that fails to start as failed,
    # so the remote configuration product must not leave the poller running.
    from ddtrace.internal.remoteconfig import worker as worker_module
    from ddtrace.internal.remoteconfig.products import client as product
    from ddtrace.internal.remoteconfig.worker import RemoteConfigPoller
    from ddtrace.internal.service import ServiceStatus
    from tests.utils import override_global_config

    poller = RemoteConfigPoller()
    fork_events = []
    starts = []
    monkeypatch.setattr(worker_module, "remoteconfig_poller", poller)
    monkeypatch.setattr(poller._client, "ensure_native", lambda: None)
    monkeypatch.setattr(worker_module.forksafe, "register_before_fork", lambda hook: fork_events.append("register"))
    monkeypatch.setattr(worker_module.forksafe, "unregister_before_fork", lambda hook: fork_events.append("unregister"))

    def start():
        starts.append(1)
        poller.status = ServiceStatus.RUNNING

    monkeypatch.setattr(poller, "start", start)

    def fail_after_partial_registration():
        poller.register_callback(RemoteConfigProduct.AgentConfig, _Sink())
        poller.enable_product(RemoteConfigProduct.AgentConfig)
        raise RuntimeError("registration failed")

    monkeypatch.setattr(product, "_register_rc_products", fail_after_partial_registration)

    with override_global_config(dict(_remote_config_enabled=True)):
        with pytest.raises(RuntimeError, match="registration failed"):
            product.start()

        assert poller.status == ServiceStatus.STOPPED
        assert poller._client._product_callbacks == {}
        assert poller._client._enabled_products == set()
        assert poller._before_fork_registered is False
        assert fork_events == ["register", "unregister"]

        # A later registration can start the poller again.
        assert poller.enable() is True

    assert starts == [1, 1]


@contextlib.contextmanager
def _agentless_settings(**env):
    """Drive the agentless settings singleton the RC client reads.

    RemoteConfigClient.agentless comes from _agentless.config, which resolves once at import, so
    override_global_config cannot reach it -- the environment has to be changed and the singleton
    re-resolved against it. Its own MonkeyPatch keeps the restore to these variables.
    """
    from tests.utils import reinitialize_agentless_config

    with pytest.MonkeyPatch.context() as mp:
        for name, value in env.items():
            mp.setenv(name, value)
        reinitialize_agentless_config()
        yield
    reinitialize_agentless_config()


def test_agentless_client_targets_the_backend_directly(monkeypatch):
    # DD_AGENTLESS_ENABLED must hand the native client the credentials it needs to
    # reach config.<site> itself, and the poller must skip the agent handshake
    # there is no agent to make.
    from ddtrace.internal.remoteconfig import client as client_mod
    from ddtrace.internal.remoteconfig import worker as worker_mod
    from tests.utils import override_global_config

    captured = {}

    def _fake_native(_runtime, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(client_mod, "get_hostname", lambda: "a-host")
    monkeypatch.setattr("ddtrace.internal.native.RemoteConfigClient", _fake_native)

    with (
        _agentless_settings(DD_AGENTLESS_ENABLED="true", DD_API_KEY="an-api-key"),
        override_global_config(dict(_agentless_enabled=True, _dd_api_key="an-api-key", _dd_site="datad0g.com")),
    ):
        poller = worker_mod.RemoteConfigPoller()
        assert poller._client.agentless is True
        assert poller._state == poller._online

        poller._client.ensure_native()

    assert captured["site"] == "datad0g.com"
    assert captured["api_key"] == "an-api-key"
    assert captured["hostname"] == "a-host"


def test_agent_client_is_not_given_intake_credentials(monkeypatch):
    from ddtrace.internal.remoteconfig import worker as worker_mod
    from tests.utils import override_global_config

    captured = {}

    def _fake_native(_runtime, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("ddtrace.internal.native.RemoteConfigClient", _fake_native)

    with (
        _agentless_settings(DD_AGENTLESS_ENABLED="false"),
        override_global_config(dict(_agentless_enabled=False, _dd_api_key="an-api-key")),
    ):
        poller = worker_mod.RemoteConfigPoller()
        assert poller._client.agentless is False
        assert poller._state == poller._agent_check

        poller._client.ensure_native()

    assert "site" not in captured
    assert "api_key" not in captured
    # Only the agentless fetcher carries a server-recommended interval.
    assert poller._client.refresh_interval() is None


def test_switch_to_agentless_rebuilds_the_client_against_the_intake(monkeypatch):
    """Callers that settle agentless after import need the client repointed, not disabled."""
    from ddtrace.internal.remoteconfig import client as client_mod
    from ddtrace.internal.remoteconfig import worker as worker_mod
    from tests.utils import override_global_config

    captured = []

    def _fake_native(_runtime, **kwargs):
        captured.append(kwargs)
        return object()

    monkeypatch.setattr(client_mod, "get_hostname", lambda: "a-host")
    monkeypatch.setattr("ddtrace.internal.native.RemoteConfigClient", _fake_native)

    with _agentless_settings(DD_AGENTLESS_ENABLED="false"):
        poller = worker_mod.RemoteConfigPoller()
        poller._client.ensure_native()
        assert poller._client.agentless is False
        assert "api_key" not in captured[-1]

        with override_global_config(dict(_dd_api_key="a-late-api-key", _dd_site="datad0g.com")):
            assert poller.switch_to_agentless() is True

            assert poller._client.agentless is True
            # No agent left to negotiate /v0.7/config with.
            assert poller._state == poller._online

            poller._client.ensure_native()
            assert captured[-1]["api_key"] == "a-late-api-key"
            assert captured[-1]["site"] == "datad0g.com"


def test_switch_to_agentless_keeps_products_and_capabilities(monkeypatch):
    """The rebuild drops only the native client; what the products registered has to survive."""
    from ddtrace.internal.remoteconfig import worker as worker_mod
    from tests.utils import override_global_config

    monkeypatch.setattr("ddtrace.internal.native.RemoteConfigClient", lambda _runtime, **kwargs: object())

    with _agentless_settings(DD_AGENTLESS_ENABLED="false"):
        poller = worker_mod.RemoteConfigPoller()
        poller._client.enable_product(RemoteConfigProduct.AsmFeatures)
        client_id = poller._client.id
        products = set(poller._client._enabled_products)
        capabilities = list(poller._client._capability_values)

        with override_global_config(dict(_dd_api_key="a-late-api-key", _dd_site="datad0g.com")):
            poller.switch_to_agentless()

        assert poller._client.id == client_id
        assert set(poller._client._enabled_products) == products
        assert list(poller._client._capability_values) == capabilities


def test_switch_to_agentless_is_a_noop_when_already_agentless(monkeypatch):
    from ddtrace.internal.remoteconfig import worker as worker_mod

    monkeypatch.setattr("ddtrace.internal.native.RemoteConfigClient", lambda _runtime, **kwargs: object())

    with _agentless_settings(DD_AGENTLESS_ENABLED="true", DD_API_KEY="an-api-key"):
        poller = worker_mod.RemoteConfigPoller()
        native = poller._client.ensure_native()

        assert poller.switch_to_agentless() is True
        # Already pointed at the intake, so the native client is left alone.
        assert poller._client.ensure_native() is native


def test_switch_to_agentless_refuses_without_an_api_key(monkeypatch):
    """Nothing to authenticate with, so leave Remote Configuration on the agent."""
    from ddtrace.internal.remoteconfig import worker as worker_mod
    from tests.utils import override_global_config

    monkeypatch.setattr("ddtrace.internal.native.RemoteConfigClient", lambda _runtime, **kwargs: object())

    with _agentless_settings(DD_AGENTLESS_ENABLED="false"):
        poller = worker_mod.RemoteConfigPoller()

        with override_global_config(dict(_dd_api_key=None)):
            assert poller.switch_to_agentless() is False

        assert poller._client.agentless is False
        assert poller._state == poller._agent_check


def test_llmobs_agentless_alone_keeps_remote_configuration_on_the_agent(monkeypatch):
    """Remote Configuration waits for background agent discovery before choosing its transport."""
    with _agentless_settings(DD_AGENTLESS_ENABLED="false", DD_LLMOBS_AGENTLESS_ENABLED="true", DD_API_KEY="an-api-key"):
        assert RemoteConfigClient().agentless is False


def test_agentless_stays_on_the_agent_when_the_build_lacks_support(monkeypatch):
    """Serverless builds leave agentless Remote Configuration out, so the agent is used."""
    from ddtrace.internal.remoteconfig import client as client_mod
    from ddtrace.internal.remoteconfig import worker as worker_mod

    monkeypatch.setattr(client_mod, "REMOTE_CONFIG_AGENTLESS_SUPPORTED", False)
    monkeypatch.setattr("ddtrace.internal.native.RemoteConfigClient", lambda _runtime, **kwargs: object())

    with _agentless_settings(DD_AGENTLESS_ENABLED="true", DD_API_KEY="an-api-key"):
        poller = worker_mod.RemoteConfigPoller()

        assert poller._client.agentless is False
        assert poller._state == poller._agent_check
        assert poller.switch_to_agentless() is False
        assert poller._client.agentless is False


@pytest.mark.parametrize(
    "info,api_key,supported,llmobs_agentless,requests",
    [
        ({"endpoints": ["/v0.7/config"]}, "an-api-key", True, "true", [False]),
        ({"endpoints": ["v0.7/config"]}, "an-api-key", True, "true", [False]),
        ({"endpoints": None}, "an-api-key", True, "true", [True]),
        ({}, "an-api-key", True, "true", [True]),
        ({"endpoints": ["/v0.4/traces"]}, "an-api-key", True, "true", [True]),
        (None, "an-api-key", True, "true", [True]),
        (None, None, True, "true", []),
        (None, "an-api-key", False, "true", []),
        (None, "an-api-key", True, "false", []),
    ],
)
def test_llmobs_agentless_discovers_transport_before_activation(
    monkeypatch, info, api_key, supported, llmobs_agentless, requests
):
    from ddtrace.internal import agent
    from ddtrace.internal.remoteconfig import client as client_mod
    from ddtrace.internal.remoteconfig.worker import RemoteConfigPoller
    from tests.utils import override_global_config

    monkeypatch.setattr(agent, "info", lambda: info)
    monkeypatch.setattr(client_mod, "REMOTE_CONFIG_AGENTLESS_SUPPORTED", supported)
    with (
        _agentless_settings(
            DD_AGENTLESS_ENABLED="false",
            _DD_APM_TRACING_AGENTLESS_ENABLED="false",
            DD_CIVISIBILITY_AGENTLESS_ENABLED="false",
            DD_LLMOBS_AGENTLESS_ENABLED=llmobs_agentless,
        ),
        override_global_config(
            dict(_dd_api_key=api_key, _llmobs_enabled=False, _llmobs_agentless_enabled=llmobs_agentless == "true")
        ),
    ):
        poller = RemoteConfigPoller()
        polled_transports = []

        def request():
            polled_transports.append(poller._client.agentless)
            return True

        monkeypatch.setattr(poller._client, "request", request)
        poller._state()

        assert polled_transports == requests
        assert poller._client.agentless is (requests == [True])
        assert poller._state == (poller._online if requests else poller._agent_check)


@pytest.mark.parametrize("llmobs_agentless", [False, True])
def test_remote_config_waits_for_a_late_agent_without_an_api_key(llmobs_agentless):
    from unittest import mock

    from ddtrace.internal import agent
    from ddtrace.internal.remoteconfig.worker import RemoteConfigPoller
    from tests.utils import override_global_config

    with (
        _agentless_settings(DD_AGENTLESS_ENABLED="false"),
        override_global_config(dict(_dd_api_key=None, _llmobs_agentless_enabled=llmobs_agentless)),
    ):
        poller = RemoteConfigPoller()
        with (
            mock.patch.object(
                agent, "info", side_effect=[ConnectionRefusedError(), None, {"endpoints": ["/v0.7/config"]}]
            ),
            mock.patch.object(poller._client, "request", return_value=True) as request,
        ):
            for _ in range(2):
                poller._state()
                request.assert_not_called()
                assert poller._state == poller._agent_check
                assert poller._client.agentless is False

            poller._state()
            request.assert_called_once_with()
            assert poller._state == poller._online
            assert poller._client.agentless is False
