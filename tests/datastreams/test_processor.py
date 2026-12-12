import contextvars
import gzip
import logging
import os
import random
import signal
import struct
import time
from unittest import mock

import msgpack
import pytest

from ddtrace.internal import process_tags
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.datastreams.processor import ConsumerPartitionKey
from ddtrace.internal.datastreams.processor import DataStreamsCtx
from ddtrace.internal.datastreams.processor import DataStreamsProcessor
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.processor import PartitionKey
from ddtrace.internal.datastreams.processor import _compute_pathway_hash
from ddtrace.internal.native import DDSketch
from ddtrace.internal.utils.fnv import fnv1_64


processor = DataStreamsProcessor("http://localhost:8126")
mocked_time = 1642544540


def _decode_datastreams_payload(payload):
    decompressed = gzip.decompress(payload)
    decoded = msgpack.unpackb(decompressed, raw=False, strict_map_key=False)

    return decoded


def _ignore_dsm_flush_err(stderr):
    # DSM flushes on atexit; in CI the test agent may reject the payload, which
    # logs an error to stderr. Tests that don't exercise the flush path should ignore it.
    for line in stderr.splitlines():
        if not line.strip():
            continue
        if "failed to send data stream stats payload" in line:
            continue
        return False
    return True


def test_periodic_payload_process_tags():
    processor = DataStreamsProcessor("http://localhost:8126")
    try:
        captured_payloads = []
        with mock.patch.object(processor, "_flush_stats_with_backoff", side_effect=captured_payloads.append):
            processor.on_checkpoint_creation(1, 2, ["direction:out", "topic:topicA", "type:kafka"], 1642544540, 1, 1)
            processor.periodic()

        assert captured_payloads, "expected periodic to send a payload"
        decoded = _decode_datastreams_payload(captured_payloads[0])
        assert decoded["Service"] == processor._service
        assert decoded["TracerVersion"] == processor._version
        assert decoded["Lang"] == "python"
        assert decoded["Hostname"] == processor._hostname
        assert "ProcessTags" in decoded
        assert isinstance(decoded["ProcessTags"], list)
        assert all(isinstance(x, str) and ":" in x for x in decoded["ProcessTags"])
    finally:
        processor.stop()
        processor.join()


def test_periodic_logs_warning_on_flush_failure(caplog):
    # DSMS-144 — when retry-budget is exhausted, the customer-facing log
    # must (a) be WARNING (not ERROR) so it doesn't trip alerting on benign flush
    # failures, (b) preserve the leading phrase for customers' existing log-based
    # alerts, (c) explain impact, (d) include the exception cause inline for triage,
    # and (e) NOT include a multi-line traceback (which is what made the original
    # ERROR-level message look like a crash).
    processor = DataStreamsProcessor("http://localhost:8126")
    try:
        with mock.patch.object(
            processor,
            "_flush_stats_with_backoff",
            side_effect=TimeoutError("timed out"),
        ):
            processor.on_checkpoint_creation(1, 2, ["direction:out", "topic:topicA", "type:kafka"], 1642544540, 1, 1)
            with caplog.at_level(logging.DEBUG, logger="ddtrace.internal.datastreams.processor"):
                processor.periodic()

        warning_records = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and r.name == "ddtrace.internal.datastreams.processor"
        ]

        assert len(warning_records) == 1
        msg = warning_records[0].getMessage()
        assert "retry limit exceeded submitting pathway stats" in msg
        assert "last 10 seconds of DSM data is dropped" in msg
        assert "timed out" in msg
        assert warning_records[0].exc_info is None
    finally:
        processor.stop()
        processor.join()


def test_data_streams_processor():
    now = time.time()
    processor.on_checkpoint_creation(1, 2, ["direction:out", "topic:topicA", "type:kafka"], now, 1, 1)
    processor.on_checkpoint_creation(1, 2, ["direction:out", "topic:topicA", "type:kafka"], now, 1, 2)
    processor.on_checkpoint_creation(1, 2, ["direction:out", "topic:topicA", "type:kafka"], now, 1, 4)
    processor.on_checkpoint_creation(2, 4, ["direction:in", "topic:topicA", "type:kafka"], now, 1, 2)
    now_ns = int(now * 1e9)
    bucket_time_ns = int(now_ns - (now_ns % 1e10))
    aggr_key_1 = (",".join(["direction:out", "topic:topicA", "type:kafka"]), 1, 2)
    aggr_key_2 = (",".join(["direction:in", "topic:topicA", "type:kafka"]), 2, 4)
    assert processor._buckets[bucket_time_ns].pathway_stats[aggr_key_1].full_pathway_latency.count == 3
    assert processor._buckets[bucket_time_ns].pathway_stats[aggr_key_2].full_pathway_latency.count == 1


@pytest.mark.subprocess(err=_ignore_dsm_flush_err)
def test_new_pathway_uses_container_tags_hash():
    from ddtrace.internal.datastreams.processor import DataStreamsProcessor
    from ddtrace.internal.process_tags import compute_base_hash

    processor = DataStreamsProcessor("http://localhost:8126")
    mocked_time = 1642544540

    ctx = processor.new_pathway(now_sec=mocked_time)
    ctx.set_checkpoint(["direction:out", "topic:topicA", "type:kafka"])
    hash_without_base = ctx.hash

    compute_base_hash("container-hash-123")
    ctx_with_base = processor.new_pathway(now_sec=mocked_time)
    ctx_with_base.set_checkpoint(["direction:out", "topic:topicA", "type:kafka"])
    hash_with_base = ctx_with_base.hash

    assert hash_without_base != hash_with_base


@pytest.mark.subprocess(err=_ignore_dsm_flush_err)
def test_new_pathway_uses_process_tags_hash_without_compute_base_hash():
    from ddtrace.internal import process_tags
    from ddtrace.internal.datastreams.processor import DataStreamsProcessor

    processor = DataStreamsProcessor("http://localhost:8126")
    mocked_time = 1642544540
    tags = ["direction:out", "topic:topicA", "type:kafka"]

    # Trigger lazy process tags initialization, which should compute a base hash even
    # before we receive any container hash from the agent.
    _ = process_tags.process_tags
    assert process_tags.base_hash is not None
    assert process_tags.base_hash_bytes

    ctx_with_base = processor.new_pathway(now_sec=mocked_time)
    ctx_with_base.set_checkpoint(tags)
    hash_with_base = ctx_with_base.hash

    assert hash_with_base is not None


def _reference_pathway_hash(service, env, base_hash_bytes, tags, parent_hash):
    def get_bytes(s):
        return bytes(s, encoding="utf-8")

    b = get_bytes(service) + get_bytes(env) + base_hash_bytes
    for t in tags:
        b += get_bytes(t)
    node_hash = fnv1_64(b)
    return fnv1_64(struct.pack("<Q", node_hash) + struct.pack("<Q", parent_hash))


def _cache_counts():
    info = _compute_pathway_hash.cache_info()
    return info.hits, info.misses


def _assert_miss(before):
    hits, misses = before
    assert _cache_counts() == (hits, misses + 1)


def _assert_hit(before):
    hits, misses = before
    assert _cache_counts() == (hits + 1, misses)


def test_compute_hash_matches_uncached_reference():
    _compute_pathway_hash.cache_clear()
    rng = random.Random(1234)
    alphabet = "abcXYZ019:_-é漢🙂"

    def random_text():
        return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12)))

    ctx = processor.new_pathway()
    for base_hash_bytes in (b"", struct.pack("<Q", 0xDEADBEEFCAFEF00D)):
        with mock.patch.object(process_tags, "base_hash_bytes", base_hash_bytes):
            for _ in range(500):
                ctx.service = random_text()
                ctx.env = random_text()
                tags = [random_text() for _ in range(rng.randint(0, 6))]
                parent_hash = rng.randrange(2**64)
                expected = _reference_pathway_hash(ctx.service, ctx.env, base_hash_bytes, tags, parent_hash)
                # First call computes the hash, second call is served from the cache.
                before = _cache_counts()
                assert ctx._compute_hash(tags, parent_hash) == expected
                _assert_miss(before)
                before = _cache_counts()
                assert ctx._compute_hash(tags, parent_hash) == expected
                _assert_hit(before)


def test_compute_hash_cache_tracks_every_input():
    _compute_pathway_hash.cache_clear()
    ctx = processor.new_pathway()
    tags = ["direction:out", "topic:topicA", "type:kafka"]
    before = _cache_counts()
    base = ctx._compute_hash(tags, 7)
    _assert_miss(before)

    before = _cache_counts()
    assert ctx._compute_hash(list(tags), 7) == base
    _assert_hit(before)
    assert ctx._compute_hash(tags, 8) != base
    assert ctx._compute_hash(list(reversed(tags)), 7) != base
    with mock.patch.object(process_tags, "base_hash_bytes", struct.pack("<Q", 42)):
        assert ctx._compute_hash(tags, 7) != base
    before = _cache_counts()
    assert ctx._compute_hash(tags, 7) == base
    _assert_hit(before)

    service = ctx.service
    ctx.service = service + "-other"
    assert ctx._compute_hash(tags, 7) != base
    ctx.service = service
    ctx.env += "-other"
    assert ctx._compute_hash(tags, 7) != base


def test_compute_hash_normalizes_str_subclass_tags():
    class UnhashableStr(str):
        __hash__ = None  # type: ignore[assignment]

    class CustomEncodeStr(str):
        def encode(self, encoding="utf-8", errors="strict"):
            return b"custom-encoded"

    _compute_pathway_hash.cache_clear()
    ctx = processor.new_pathway()
    plain_tags = ["direction:out", "topic:topicA", "type:kafka"]
    subclass_tags = [UnhashableStr("direction:out"), CustomEncodeStr("topic:topicA"), "type:kafka"]
    expected = _reference_pathway_hash(ctx.service, ctx.env, process_tags.base_hash_bytes, subclass_tags, 7)

    before = _cache_counts()
    assert ctx._compute_hash(subclass_tags, 7) == expected
    _assert_miss(before)

    before = _cache_counts()
    assert ctx._compute_hash(plain_tags, 7) == expected
    _assert_hit(before)


def test_data_streams_loop_protection():
    ctx = processor.set_checkpoint(["direction:in", "topic:topicA", "type:kafka"])
    parent_hash = ctx.hash
    processor.set_checkpoint(["direction:out", "topic:topicB", "type:kafka"])
    # the application sends data downstream to two different places.
    # Use the consume checkpoint as the parent
    child_hash = processor.set_checkpoint(["direction:out", "topic:topicB", "type:kafka"]).hash
    expected_child_hash = ctx._compute_hash(["direction:out", "topic:topicB", "type:kafka"], parent_hash)
    assert child_hash == expected_child_hash


def test_set_checkpoint_leaves_pathways_held_by_copied_contexts_unchanged():
    p = DataStreamsProcessor("http://localhost:8126")
    consume = p.set_checkpoint(["direction:in", "topic:topicA", "type:kafka"])
    consume_hash = consume.hash
    produce_b = contextvars.copy_context().run(p.set_checkpoint, ["direction:out", "topic:topicB", "type:kafka"])
    produce_b_hash = produce_b.hash
    produce_c = contextvars.copy_context().run(p.set_checkpoint, ["direction:out", "topic:topicC", "type:kafka"])

    assert consume.hash == consume_hash
    assert produce_b.hash == produce_b_hash
    assert produce_b_hash == consume._compute_hash(["direction:out", "topic:topicB", "type:kafka"], consume_hash)
    assert produce_c.hash == consume._compute_hash(["direction:out", "topic:topicC", "type:kafka"], consume_hash)
    assert p._current_context.get() is consume


def test_kafka_offset_monitoring():
    # Use a standalone processor to avoid shared-state races with the module-level processor's
    # background thread (which drains buckets every 10s) and cross-test contamination.
    p = DataStreamsProcessor("http://localhost:8126")
    now = time.time()
    p.track_kafka_commit("group1", "topic1", 1, 10, now)
    p.track_kafka_commit("group1", "topic1", 1, 14, now)
    p.track_kafka_produce("topic1", 1, 34, now)
    p.track_kafka_produce("topic1", 2, 10, now)
    now_ns = int(now * 1e9)
    bucket_time_ns = int(now_ns - (now_ns % 1e10))
    assert p._buckets[bucket_time_ns].latest_produce_offsets[PartitionKey("topic1", 1, "")] == 34
    assert p._buckets[bucket_time_ns].latest_produce_offsets[PartitionKey("topic1", 2, "")] == 10
    assert p._buckets[bucket_time_ns].latest_commit_offsets[ConsumerPartitionKey("group1", "topic1", 1, "")] == 14


def test_kafka_offset_monitoring_with_cluster_id():
    # Use a standalone processor to avoid shared-state races and cross-test contamination.
    p = DataStreamsProcessor("http://localhost:8126")
    now = time.time()
    cluster = "test-cluster-abc"
    p.track_kafka_commit("group1", "topic1", 1, 10, now, cluster_id=cluster)
    p.track_kafka_commit("group1", "topic1", 1, 14, now, cluster_id=cluster)
    p.track_kafka_produce("topic1", 1, 34, now, cluster_id=cluster)
    p.track_kafka_produce("topic1", 2, 10, now, cluster_id=cluster)
    now_ns = int(now * 1e9)
    bucket_time_ns = int(now_ns - (now_ns % 1e10))
    assert p._buckets[bucket_time_ns].latest_produce_offsets[PartitionKey("topic1", 1, cluster)] == 34
    assert p._buckets[bucket_time_ns].latest_produce_offsets[PartitionKey("topic1", 2, cluster)] == 10
    assert p._buckets[bucket_time_ns].latest_commit_offsets[ConsumerPartitionKey("group1", "topic1", 1, cluster)] == 14

    # Verify cluster_id is present in bucket keys -- safe to iterate all keys since this
    # standalone processor only contains entries from this test.
    bucket = p._buckets[bucket_time_ns]
    for key in bucket.latest_commit_offsets:
        assert key.cluster_id == cluster
    for key in bucket.latest_produce_offsets:
        assert key.cluster_id == cluster


def test_kafka_offset_monitoring_without_cluster_id_omits_tag():
    """When cluster_id is empty, the kafka_cluster_id tag should not appear in bucket keys."""
    # Use a standalone processor to avoid shared-state races and cross-test contamination.
    p = DataStreamsProcessor("http://localhost:8126")
    now = time.time()
    p.track_kafka_commit("group1", "topic_no_cluster", 0, 5, now)
    p.track_kafka_produce("topic_no_cluster", 0, 20, now)
    now_ns = int(now * 1e9)
    bucket_time_ns = int(now_ns - (now_ns % 1e10))
    bucket = p._buckets[bucket_time_ns]
    commit_key = ConsumerPartitionKey("group1", "topic_no_cluster", 0, "")
    produce_key = PartitionKey("topic_no_cluster", 0, "")
    assert bucket.latest_commit_offsets[commit_key] == 5
    assert bucket.latest_produce_offsets[produce_key] == 20
    assert commit_key.cluster_id == ""
    assert produce_key.cluster_id == ""


def test_kafka_offset_serialization_cluster_id_tag():
    """Verify _serialize_buckets emits kafka_cluster_id tag when present and omits it when empty."""
    # Use a standalone processor so _serialize_buckets() doesn't drain the shared one.
    p = DataStreamsProcessor("http://localhost:8126")
    now = time.time()
    cluster = "serialize-test-cluster"
    p.track_kafka_commit("grp", "topic_has_cluster", 0, 10, now, cluster_id=cluster)
    p.track_kafka_produce("topic_has_cluster", 0, 20, now, cluster_id=cluster)
    p.track_kafka_commit("grp", "topic_no_cluster", 0, 5, now)
    p.track_kafka_produce("topic_no_cluster", 0, 15, now)

    serialized = p._serialize_buckets()
    all_backlogs = []
    for s in serialized:
        all_backlogs.extend(s.get("Backlogs", []))

    with_cluster = [b for b in all_backlogs if any(t == "topic:topic_has_cluster" for t in b["Tags"])]
    without_cluster = [b for b in all_backlogs if any(t == "topic:topic_no_cluster" for t in b["Tags"])]

    assert len(with_cluster) >= 1
    for b in with_cluster:
        assert "kafka_cluster_id:" + cluster in b["Tags"]

    assert len(without_cluster) >= 1
    for b in without_cluster:
        assert all(not t.startswith("kafka_cluster_id:") for t in b["Tags"])


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX SIGTERM handling")
def test_processor_atexit(python_process, tmp_path):
    code = """
import os
import pytest
import sys
import time

from ddtrace.internal.datastreams import data_streams_processor
from ddtrace.internal.atexit import register_on_exit_signal

def fake_flush(*args, **kwargs):
    print("Fake flush called", flush=True)

_exit = False
def set_exit():
    global _exit
    _exit = True

def run_test():
    # The exit-signal handler flushes the process processor.
    processor = data_streams_processor()
    processor._flush_stats_with_backoff = fake_flush
    processor.stop(5)  # Stop period processing/flushing

    now = time.time()
    processor.on_checkpoint_creation(1, 2, ["direction:out", "topic:topicA", "type:kafka"], now, 1, 1)
    now_ns = int(now * 1e9)
    bucket_time_ns = int(now_ns - (now_ns % 1e10))
    aggr_key = (",".join(["direction:out", "topic:topicA", "type:kafka"]), 1, 2)
    assert processor._buckets[bucket_time_ns].pathway_stats[aggr_key].full_pathway_latency.count == 1

    open(os.environ["READY_FILE"], "w").close()
    counter = 0
    while counter < 500 and not _exit:
        counter += 1
        time.sleep(0.1)

register_on_exit_signal(set_exit)
run_test()
"""

    env = os.environ.copy()
    env["DD_DATA_STREAMS_ENABLED"] = "True"
    ready = tmp_path / "ready"
    env["READY_FILE"] = str(ready)
    with python_process.start(code, env=env, ddtrace_run=True) as child:
        child.wait_until(ready.exists)
        child.process.terminate()
        result = child.wait()
    result.check_returncode(-signal.SIGTERM)
    assert result.stdout.decode().strip() == "Fake flush called"


def test_processor_flushes_on_sigint(ddtrace_run_python_code_in_subprocess):
    """DataStreamsProcessor must flush on SIGINT without producing a ddtrace traceback."""
    code = """
import os
import signal
import time
from ddtrace.internal.datastreams import data_streams_processor

def fake_flush(*args, **kwargs):
    print("Fake flush called", flush=True)

processor = data_streams_processor()
processor._flush_stats_with_backoff = fake_flush
now = time.time()
processor.on_checkpoint_creation(1, 2, ["direction:out", "topic:test", "type:kafka"], now, 1, 1)
os.kill(os.getpid(), signal.SIGINT)
"""
    env = os.environ.copy()
    env["DD_DATA_STREAMS_ENABLED"] = "True"
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(code, env=env, timeout=5)
    assert "Fake flush called" in out.decode()
    assert b"wrap_signals" not in err


def test_processor_flushes_on_sigint_asyncio(ddtrace_run_python_code_in_subprocess):
    """DataStreamsProcessor must flush via atexit when SIGINT interrupts asyncio.run().

    Under asyncio.Runner, SIGINT is consumed by asyncio's own handler rather than
    Python's default_int_handler, so the flush relies on the atexit.register hook
    added alongside register_on_exit_signal.
    """
    code = """
import asyncio
import os
import signal
import time
from ddtrace.internal.datastreams.processor import DataStreamsProcessor

def fake_flush(*args, **kwargs):
    print("Fake flush called", flush=True)

processor = DataStreamsProcessor("http://localhost:8126")
processor._flush_stats_with_backoff = fake_flush
now = time.time()
processor.on_checkpoint_creation(1, 2, ["direction:out", "topic:test", "type:kafka"], now, 1, 1)

async def main():
    asyncio.get_event_loop().call_later(0.1, os.kill, os.getpid(), signal.SIGINT)
    await asyncio.sleep(10)

asyncio.run(main())
"""
    env = os.environ.copy()
    env["DD_DATA_STREAMS_ENABLED"] = "True"
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(code, env=env, timeout=5)
    assert "Fake flush called" in out.decode()
    assert b"wrap_signals" not in err


def test_threaded_import(ddtrace_run_python_code_in_subprocess):
    code = """
import pytest
import sys
import time
import threading

from ddtrace.internal.datastreams.processor import DataStreamsProcessor

def fake_flush(*args, **kwargs):
    print("Fake flush called")

def run_test():
    processor = DataStreamsProcessor("http://localhost:8126")

t = threading.Thread(target=run_test)
t.start()
t.join()
"""

    env = os.environ.copy()
    env["DD_DATA_STREAMS_ENABLED"] = "True"
    out, err, status, _ = ddtrace_run_python_code_in_subprocess(code, env=env, timeout=5)
    assert err.decode().strip() == ""


@mock.patch("time.time", mock.MagicMock(return_value=mocked_time))
def test_dsm_pathway_codec_encode_base64():
    encoded_string = "10nVzXmeKoDApcX0zV/ApcX0zV8="  # pathway hash is: 9235368231858162135

    ctx = processor.new_pathway()
    ctx.hash = 9235368231858162135

    assert ctx.pathway_start_sec == mocked_time
    assert ctx.current_edge_start_sec == mocked_time

    carrier = {}
    DsmPathwayCodec.encode(ctx, carrier)

    assert PROPAGATION_KEY_BASE_64 in carrier
    assert carrier[PROPAGATION_KEY_BASE_64] == encoded_string


def test_dsm_pathway_codec_decode_base64():
    encoded_string = "10nVzXmeKoDApcX0zV/ApcX0zV8="  # pathway hash is: 9235368231858162135
    decoded_hash = 9235368231858162135

    carrier = {PROPAGATION_KEY_BASE_64: encoded_string}
    ctx = DsmPathwayCodec.decode(carrier, processor)

    assert ctx.hash == decoded_hash
    assert ctx.pathway_start_sec == mocked_time
    assert ctx.current_edge_start_sec == mocked_time


def test_dsm_pathway_codec_decode_base64_deprecated_context_key():
    encoded_string = "10nVzXmeKoDApcX0zV/ApcX0zV8="  # pathway hash is: 9235368231858162135
    decoded_hash = 9235368231858162135

    carrier = {PROPAGATION_KEY: encoded_string}
    ctx = DsmPathwayCodec.decode(carrier, processor)

    assert ctx.hash == decoded_hash
    assert ctx.pathway_start_sec == mocked_time
    assert ctx.current_edge_start_sec == mocked_time


def test_dsm_pathway_codec_decode_byte_encoding():
    encoded_string = (
        b"\xd7I\xd5\xcdy\x9e*\x80\xc0\xa5\xc5\xf4\xcd_\xc0\xa5\xc5\xf4\xcd_"  # pathway hash is: 9235368231858162135
    )
    decoded_hash = 9235368231858162135

    carrier = {PROPAGATION_KEY: encoded_string}
    ctx = DsmPathwayCodec.decode(carrier, processor)

    assert ctx.hash == decoded_hash
    assert ctx.pathway_start_sec == mocked_time
    assert ctx.current_edge_start_sec == mocked_time


@mock.patch("time.time", mock.MagicMock(return_value=mocked_time))
def test_dsm_pathway_codec_decode_no_context():
    carrier = {}
    ctx = DsmPathwayCodec.decode(carrier, processor)

    assert ctx.hash == processor.new_pathway().hash
    assert ctx.pathway_start_sec == mocked_time
    assert ctx.current_edge_start_sec == mocked_time


@pytest.mark.subprocess(
    env={"DD_DATA_STREAMS_ENABLED": "true", "_DD_TRACE_STATS_WRITER_INTERVAL": "1000"},
    status=-15,
    out="flushed\n",
    err=_ignore_dsm_flush_err,
)
def test_processor_created_at_import_flushes_once_on_sigterm():
    """The processor created when the package is imported is flushed once by SIGTERM."""
    import os
    import signal

    from ddtrace.internal import datastreams
    import ddtrace.internal.datastreams.processor  # noqa: F401

    processor = datastreams.data_streams_processor()
    processor._flush_stats_with_backoff = lambda payload: print("flushed", flush=True)
    processor.set_checkpoint(["direction:out", "topic:sigterm-topic", "type:kafka"])
    os.kill(os.getpid(), signal.SIGTERM)


@pytest.mark.subprocess(
    env={"DD_DATA_STREAMS_ENABLED": "true", "_DD_TRACE_STATS_WRITER_INTERVAL": "1000"},
    status=-15,
    out="flushed\napp handler\n",
    err=_ignore_dsm_flush_err,
)
def test_processor_created_on_main_thread_reregisters_after_app_replaces_sigterm():
    """A main-thread reset re-registers the handler the app replaced, chaining the app's one."""
    import os
    import signal

    from ddtrace.internal import datastreams
    from ddtrace.internal.datastreams import product

    product.start()

    def app_handler(sig, frame):
        print("app handler", flush=True)
        signal.signal(sig, signal.SIG_DFL)
        signal.raise_signal(sig)

    signal.signal(signal.SIGTERM, app_handler)
    processor = datastreams.data_streams_processor(reset=True)
    processor._flush_stats_with_backoff = lambda payload: print("flushed", flush=True)
    processor.set_checkpoint(["direction:out", "topic:sigterm-topic", "type:kafka"])
    os.kill(os.getpid(), signal.SIGTERM)


@pytest.mark.subprocess(
    env={"DD_DATA_STREAMS_ENABLED": "true", "_DD_TRACE_STATS_WRITER_INTERVAL": "1000"},
    status=-15,
    out="flushed\napp handler\n",
    err=_ignore_dsm_flush_err,
)
def test_processor_shuts_down_quietly_when_app_sigterm_handler_chains_dsm_handler():
    """An app handler chaining DSM's earlier one runs the shutdown twice: one flush, no shutdown warning."""
    import logging
    import os
    import signal

    from ddtrace.internal import datastreams
    from ddtrace.internal.datastreams import product

    class PrintShutdownWarnings(logging.Handler):
        def emit(self, record):
            if "Failed to shutdown" in record.getMessage():
                print("warning: " + record.getMessage(), flush=True)

    logging.getLogger("ddtrace.internal.datastreams.processor").addHandler(PrintShutdownWarnings())

    product.start()
    previous_handler = signal.getsignal(signal.SIGTERM)

    def app_handler(sig, frame):
        print("app handler", flush=True)
        previous_handler(sig, frame)

    signal.signal(signal.SIGTERM, app_handler)
    # A main-thread reset re-registers DSM's handler on top of the app's one.
    processor = datastreams.data_streams_processor(reset=True)
    processor._flush_stats_with_backoff = lambda payload: print("flushed", flush=True)
    processor.set_checkpoint(["direction:out", "topic:sigterm-topic", "type:kafka"])
    os.kill(os.getpid(), signal.SIGTERM)


def test_dormant_processor_flushes_once_then_skips_periodic_and_exit_work():
    dormant = DataStreamsProcessor("http://localhost:8126", interval=1000)
    payloads = []
    dormant._flush_stats_with_backoff = payloads.append
    dormant.set_checkpoint(["direction:out", "topic:dormant-topic", "type:kafka"])

    dormant.go_dormant()
    assert len(payloads) == 1
    dormant.periodic()
    assert len(payloads) == 1

    # Exit shutdown of a dormant processor has nothing to send.
    dormant.shutdown(timeout=1)
    assert len(payloads) == 1


def _recorded_parent_hashes(proc, topic):
    return [
        parent_hash
        for bucket in proc._buckets.values()
        for (edge_tags, _, parent_hash) in bucket.pathway_stats
        if "topic:" + topic in edge_tags.split(",")
    ]


def _quiet_processor():
    # Never sends stats, so shutdown() cannot stall on the agent.
    proc = DataStreamsProcessor("http://localhost:8126", interval=1000)
    proc._flush_stats_with_backoff = lambda payload: None
    return proc


def _upstream_pathway_bytes():
    upstream = _quiet_processor()
    try:
        ctx = upstream.new_pathway()
        ctx.set_checkpoint(["direction:out", "topic:upstream-topic", "type:kafka"])
        return ctx.hash, ctx.encode()
    finally:
        upstream.shutdown(timeout=1)


def test_wake_discards_contexts_created_while_dormant():
    def run():
        proc = _quiet_processor()
        try:
            _, encoded = _upstream_pathway_bytes()
            proc.go_dormant()
            proc.decode_pathway(encoded)
            proc.set_checkpoint(["direction:in", "topic:upstream-topic", "type:kafka"])
            proc.wake()

            proc.set_checkpoint(["direction:out", "topic:after-wake", "type:kafka"])
            assert _recorded_parent_hashes(proc, "upstream-topic") == []
            assert _recorded_parent_hashes(proc, "after-wake") == [0]
        finally:
            proc.shutdown(timeout=1)

    contextvars.copy_context().run(run)


def test_context_decoded_after_wake_continues_upstream_pathway():
    def run():
        proc = _quiet_processor()
        try:
            upstream_hash, encoded = _upstream_pathway_bytes()
            proc.go_dormant()
            proc.wake()

            decoded = proc.decode_pathway(encoded)
            assert decoded.hash == upstream_hash
            proc.set_checkpoint(["direction:in", "topic:upstream-topic", "type:kafka"])
            assert _recorded_parent_hashes(proc, "upstream-topic") == [upstream_hash]
        finally:
            proc.shutdown(timeout=1)

    contextvars.copy_context().run(run)


def test_dormant_check_runs_under_the_lock():
    proc = DataStreamsProcessor("http://localhost:8126", interval=1000)
    real_lock = proc._lock

    class _DormantOnAcquire:
        # Simulates go_dormant() landing after a writer's entry but before it takes the lock.
        def __enter__(self):
            proc._dormant = True
            return real_lock.__enter__()

        def __exit__(self, *exc):
            return real_lock.__exit__(*exc)

    proc._lock = _DormantOnAcquire()
    proc.on_checkpoint_creation(1, 0, ["direction:out", "topic:late"], time.time(), 0.0, 0.0)
    proc.track_kafka_produce("late", 0, 5, time.time())
    proc.track_kafka_commit("group", "late", 0, 5, time.time())
    assert not proc._buckets


def test_wake_on_active_processor_keeps_live_pathways():
    def run():
        proc = _quiet_processor()
        try:
            upstream_hash, encoded = _upstream_pathway_bytes()
            proc.decode_pathway(encoded)
            proc.wake()

            proc.set_checkpoint(["direction:in", "topic:upstream-topic", "type:kafka"])
            assert _recorded_parent_hashes(proc, "upstream-topic") == [upstream_hash]
        finally:
            proc.shutdown(timeout=1)

    contextvars.copy_context().run(run)


def test_reset_shuts_down_the_replaced_processor():
    from ddtrace.internal import datastreams
    from ddtrace.internal.datastreams import data_streams_processor
    from tests.utils import override_global_config

    def shutdown_unlocked(timeout):
        # The blocking shutdown must run outside the creation lock.
        assert not datastreams._processor_lock.locked()

    original = datastreams._processor
    created = []
    try:
        with override_global_config(dict(_data_streams_enabled=True)):
            replaced = data_streams_processor(reset=True)
            assert replaced is not None
            created.append(replaced)
            with mock.patch.object(replaced, "shutdown", side_effect=shutdown_unlocked) as shutdown:
                replacement = data_streams_processor(reset=True)
            created.append(replacement)
            shutdown.assert_called_once_with(timeout=5)
            assert replacement is not replaced
    finally:
        # A failed assertion can leave the replacement only in _processor.
        if datastreams._processor is not original and datastreams._processor not in created:
            created.append(datastreams._processor)
        datastreams._processor = original
        for processor in created:
            processor.shutdown(timeout=5)


def test_exit_hook_of_a_shut_down_processor_logs_nothing():
    """The exit hook of an already stopped processor, e.g. on a chained second exit signal, logs nothing."""
    from ddtrace.internal.datastreams.processor import _atexit
    from tests.utils import override_global_config

    processor = DataStreamsProcessor("http://localhost:8126")
    processor.shutdown(timeout=5)
    with (
        override_global_config(dict(_data_streams_enabled=True)),
        mock.patch("ddtrace.internal.datastreams.processor.log") as log,
    ):
        _atexit(obj=processor)
    log.warning.assert_not_called()


@pytest.mark.parametrize(
    "start_sec",
    [0.0, 0.0005, 0.063, 0.064, -0.064, -0.065, 1.0, 1642544540.123, -1642544540.0, 2.0**62 / 1e3, 1e17, -1e17],
)
@pytest.mark.parametrize("hash_value", [0, 12345, 2**64 - 1])
def test_set_checkpoint_counts_pathway_header_size(start_sec, hash_value):
    """Produce checkpoints add the size of the pathway header as encoded before the checkpoint."""
    p = DataStreamsProcessor("http://localhost:8126")
    try:
        p._current_context.set(DataStreamsCtx(p, hash_value, start_sec, start_sec))
        header = DataStreamsCtx(p, hash_value, start_sec, start_sec).encode_b64()
        with mock.patch.object(p, "on_checkpoint_creation") as checkpoint_spy:
            p.set_checkpoint(["direction:out", "topic:t", "type:kafka"], now_sec=mocked_time, payload_size=10)
            p.set_checkpoint(["direction:in", "topic:t", "type:kafka"], now_sec=mocked_time, payload_size=10)
        out_call, in_call = checkpoint_spy.call_args_list
        assert out_call.kwargs["payload_size"] == 10 + len(PROPAGATION_KEY_BASE_64) + len(header)
        assert in_call.kwargs["payload_size"] == 10
    finally:
        p.stop()
        p.join()


def test_set_checkpoint_starts_pathway_without_current_context():
    p = DataStreamsProcessor("http://localhost:8126")
    try:
        with mock.patch.object(p, "on_checkpoint_creation") as checkpoint_spy:
            ctx = p.set_checkpoint(["direction:in", "topic:t", "type:kafka"], now_sec=mocked_time)
        assert p._current_context.get() is ctx
        assert checkpoint_spy.call_args.args[1] == 0
    finally:
        p.stop()
        p.join()


def test_set_checkpoint_tags_span_with_pathway_hash():
    ctx = processor.new_pathway()
    for _ in range(2):
        span = mock.Mock()
        ctx.set_checkpoint(["direction:out", "topic:topicA", "type:kafka"], span=span)
        span._set_attribute.assert_called_once_with("pathway.hash", str(ctx.hash))


def test_set_checkpoint_aggregates_stats():
    p = DataStreamsProcessor("http://localhost:8126")
    try:
        now = 1642544540.5
        tags = ["type:kafka", "topic:t", "direction:in"]
        for payload_size in (5, 7):
            DataStreamsCtx(p, 7, now - 2, now - 1).set_checkpoint(tags, now_sec=now, payload_size=payload_size)
        with p._lock:
            serialized = p._serialize_buckets()
    finally:
        p.stop()
        p.join()

    ctx = DataStreamsCtx(p, 7, now, now)
    expected_hash = _reference_pathway_hash(ctx.service, ctx.env, process_tags.base_hash_bytes, sorted(tags), 7)

    def sketch(*values):
        s = DDSketch()
        for v in values:
            s.add(v)
        return s.to_proto()

    now_ns = int(now * 1e9)
    assert serialized == [
        {
            "Start": now_ns - (now_ns % p._bucket_size_ns),
            "Duration": p._bucket_size_ns,
            "Stats": [
                {
                    "EdgeTags": sorted(tags),
                    "Hash": expected_hash,
                    "ParentHash": 7,
                    "PathwayLatency": sketch(2.0, 2.0),
                    "EdgeLatency": sketch(1.0, 1.0),
                    "PayloadSize": sketch(5, 7),
                }
            ],
            "Backlogs": [],
        }
    ]
