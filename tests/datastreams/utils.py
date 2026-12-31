"""Test helpers for asserting against DataStreamsProcessor state.

DSM aggregates checkpoints into 10s wall-clock buckets keyed by
``now_ns - (now_ns % bucket_size_ns)`` (see
``ddtrace/internal/datastreams/processor.py``). Tests that produce + consume in
quick succession can straddle a 10s boundary, splitting state across two
buckets — so any assertion that indexes ``list(buckets.values())[0]`` will
flake.

These helpers iterate all buckets under ``processor._lock`` so the periodic
flusher can't mutate ``_buckets`` mid-read.
"""

import base64
from contextlib import contextmanager
import struct
from typing import NamedTuple
from unittest import mock

from ddtrace.internal import datastreams
from ddtrace.internal.datastreams import http
from ddtrace.internal.datastreams.encoding import encode_var_int_64
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.datastreams.processor import DataStreamsProcessor
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from tests.utils import override_global_config


PARENT = 11849898521937609503
START_MS = 1794500000000
EDGE_MS = 1794500000250
HEADER = "H4OEGOxLc6SA5MeIumj058eIumg="


def encode_header(hash_value=PARENT, extra=b""):
    data = struct.pack("<Q", hash_value) + encode_var_int_64(START_MS) + encode_var_int_64(EDGE_MS) + extra
    return base64.b64encode(data).decode()


def header_hash(headers):
    return struct.unpack("<Q", base64.b64decode(headers[PROPAGATION_KEY_BASE_64])[:8])[0]


class Checkpoint(NamedTuple):
    tags: list
    hash: int
    parent: int
    payload_size: int
    edge_latency: float
    pathway_latency: float


def max_produce_offset(processor, key):
    """Max ``latest_produce_offsets[key]`` across all DSM buckets."""
    with processor._lock:
        return max(
            (bucket.latest_produce_offsets.get(key, 0) for bucket in processor._buckets.values()),
            default=0,
        )


def max_commit_offset(processor, key):
    """Max ``latest_commit_offsets[key]`` across all DSM buckets."""
    with processor._lock:
        return max(
            (bucket.latest_commit_offsets.get(key, 0) for bucket in processor._buckets.values()),
            default=0,
        )


def all_pathway_stat_keys(processor):
    """Set of all pathway_stats keys across DSM buckets."""
    with processor._lock:
        return {key for bucket in processor._buckets.values() for key in bucket.pathway_stats.keys()}


def pathway_stats_merged(processor):
    """Merged ``pathway_stats`` dict across all DSM buckets.

    Uses ``dict.update()`` semantics — for the same key in multiple buckets, the
    last bucket's value wins, which silently loses count/sketch data. Safe for
    tests that produce one event per checkpoint key. Tests with multiple events
    per key (e.g. multi-message getmany) must aggregate counts manually instead.
    """
    with processor._lock:
        merged = {}
        for bucket in processor._buckets.values():
            merged.update(bucket.pathway_stats)
        return merged


def pathway_payload_counts(processor):
    """Payload-size counts per ``pathway_stats`` key, summed across all DSM buckets."""
    with processor._lock:
        counts = {}
        for bucket in processor._buckets.values():
            for key, stats in bucket.pathway_stats.items():
                counts[key] = counts.get(key, 0) + stats.payload_size.count
        return counts


class CheckpointRecorder:
    def __init__(self, processor):
        self.processor = processor
        self.checkpoints = []

    def _record(
        self,
        hash_value,
        parent_hash,
        edge_tags,
        now_sec,
        edge_latency_sec,
        full_pathway_latency_sec,
        payload_size=0,
    ):
        self.checkpoints.append(
            Checkpoint(edge_tags, hash_value, parent_hash, payload_size, edge_latency_sec, full_pathway_latency_sec)
        )

    def http(self, direction):
        return [c for c in self.checkpoints if c.tags == ["direction:" + direction, "type:http"]]

    def grpc(self, direction):
        return [c for c in self.checkpoints if c.tags == ["direction:" + direction, "type:grpc"]]

    @property
    def queue(self):
        return [c for c in self.checkpoints if not {"type:http", "type:grpc"} & set(c.tags)]

    def produce(self):
        self.processor.set_checkpoint(["direction:out", "topic:t", "type:kafka"], payload_size=7)

    def consume(self, header=HEADER):
        ctx = DsmPathwayCodec.decode({PROPAGATION_KEY_BASE_64: header}, self.processor)
        ctx.set_checkpoint(["direction:in", "topic:t", "type:kafka"], payload_size=7)


@contextmanager
def record_http_checkpoints():
    processor = DataStreamsProcessor("http://localhost:8126")
    recorder = CheckpointRecorder(processor)
    with (
        mock.patch.object(processor, "on_checkpoint_creation", recorder._record),
        mock.patch.object(datastreams, "_processor", processor),
        override_global_config({"_data_streams_enabled": True}),
    ):
        http.register(datastreams.data_streams_processor)
        try:
            yield recorder
        finally:
            http.unregister()
            processor.shutdown(timeout=5)
