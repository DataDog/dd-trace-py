from __future__ import annotations

import base64
from collections import defaultdict
from contextvars import ContextVar
import copy
from functools import lru_cache
from functools import partial
import gzip
import struct
import time
from typing import Any
from typing import NamedTuple
from typing import Optional
from typing import Union

from ddtrace.internal import atexit as ddtrace_atexit
from ddtrace.internal import compat
from ddtrace.internal import process_tags
from ddtrace.internal.constants import DEFAULT_SERVICE_NAME
from ddtrace.internal.native import DDSketch
from ddtrace.internal.native import decode_pathway_b64 as native_decode_pathway_b64
from ddtrace.internal.native import encode_pathway_b64 as native_encode_pathway_b64
from ddtrace.internal.service import ServiceStatusError
from ddtrace.internal.settings import env
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings._config import config
from ddtrace.internal.threads import Lock
from ddtrace.internal.utils import _human_size
from ddtrace.internal.utils.fnv import fnv1_64
from ddtrace.internal.utils.retry import fibonacci_backoff_with_jitter
from ddtrace.version import __version__

from ..agent import get_connection
from ..hostname import get_hostname
from ..logger import get_logger
from ..native._msgpack import packb
from ..periodic import PeriodicService
from .encoding import MAX_VAR_LEN_64
from .encoding import decode_var_int_64
from .encoding import encode_var_int_64
from .schemas.schema_builder import SchemaBuilder
from .schemas.schema_sampler import SchemaSampler


def gzip_compress(payload):
    return gzip.compress(payload, 1)


"""
The data streams processor aggregate stats about pathways (linked chains of services and topics)
And example of a pathway would be:

service 1 --> Kafka topic A --> service 2 --> kafka topic B --> service 3

The processor flushes stats periodically (every 10 sec) to the Datadog agent.
This powers the data streams monitoring product. More details about the product can be found here:
https://docs.datadoghq.com/data_streams/
"""

log = get_logger(__name__)

PROPAGATION_KEY = "dd-pathway-ctx"
PROPAGATION_KEY_BASE_64 = "dd-pathway-ctx-base64"
SHUTDOWN_TIMEOUT = 5

"""
PathwayAggrKey uniquely identifies a pathway to aggregate stats on.
"""
PathwayAggrKey = tuple[
    str,  # edge tags
    int,  # hash_value
    int,  # parent hash
]


class PathwayStats:
    """Aggregated pathway statistics."""

    __slots__ = ("full_pathway_latency", "edge_latency", "payload_size")

    def __init__(self):
        self.full_pathway_latency = DDSketch()
        self.edge_latency = DDSketch()
        self.payload_size = DDSketch()


class PartitionKey(NamedTuple):
    topic: str
    partition: int
    cluster_id: str


class ConsumerPartitionKey(NamedTuple):
    group: str
    topic: str
    partition: int
    cluster_id: str


class Bucket(NamedTuple):
    pathway_stats: defaultdict[PathwayAggrKey, PathwayStats]
    latest_produce_offsets: defaultdict[PartitionKey, int]
    latest_commit_offsets: defaultdict[ConsumerPartitionKey, int]


class DataStreamsProcessor(PeriodicService):
    """DataStreamsProcessor for computing, collecting and submitting data stream stats to the Datadog Agent."""

    def __init__(
        self,
        agent_url: Optional[str] = None,
        interval: Optional[float] = None,
        timeout: float = 1.0,
        retry_attempts: int = 3,
    ):
        if interval is None:
            interval = float(env.get("_DD_TRACE_STATS_WRITER_INTERVAL") or 10.0)
        super().__init__(interval=interval)
        self._enabled: bool = True
        # Set while remote config disables DSM: recordings are dropped and the flush thread skips its work (FS-9).
        self._dormant: bool = False
        # Bumped by go_dormant() and wake(): contexts from another epoch start a new pathway.
        self._epoch: int = 0
        self._agent_url = agent_url or agent_config.trace_agent_url
        self._endpoint = "/v0.1/pipeline_stats"
        self._agent_endpoint = "%s%s" % (self._agent_url, self._endpoint)
        self._timeout = timeout
        # Have the bucket size match the interval in which flushes occur.
        self._bucket_size_ns: int = int(interval * 1e9)
        self._buckets: defaultdict[int, Bucket] = defaultdict(
            lambda: Bucket(defaultdict(PathwayStats), defaultdict(int), defaultdict(int))
        )
        self._version = __version__
        self._headers: dict[str, str] = {
            "Datadog-Meta-Lang": "python",
            "Datadog-Meta-Tracer-Version": self._version,
            "Content-Type": "application/msgpack",
            "Content-Encoding": "gzip",
        }
        self._hostname = compat.ensure_text(get_hostname())
        self._service = compat.ensure_text(config._get_service(DEFAULT_SERVICE_NAME))
        self._lock = Lock()
        self._current_context: ContextVar[Optional[DataStreamsCtx]] = ContextVar(
            "datastreams_current_context", default=None
        )
        self._schema_samplers: dict[str, SchemaSampler] = {}

        self._flush_stats_with_backoff = fibonacci_backoff_with_jitter(
            attempts=retry_attempts,
            initial_wait=0.618 * self.interval / (1.618**retry_attempts) / 2,
        )(self._flush_stats)

        self._atexit_func = partial(_atexit, obj=self)
        ddtrace_atexit.register(self._atexit_func)
        self.start()

    def on_checkpoint_creation(
        self,
        hash_value: int,
        parent_hash: int,
        edge_tags: list[str],
        now_sec: float,
        edge_latency_sec: float,
        full_pathway_latency_sec: float,
        payload_size: int = 0,
    ) -> None:
        """
        on_checkpoint_creation is called every time a new checkpoint is created on a pathway. It records the
        latency to the previous checkpoint in the pathway (edge latency),
        and the latency from the very first element in the pathway (full_pathway_latency)
        the pathway is hashed to reduce amount of information transmitted in headers.

        :param hash_value: hash of the pathway, it's a hash of the edge leading to this point, and the parent hash.
        :param parent_hash: hash of the previous step in the pathway
        :param edge_tags: all tags associated with the edge leading to this step in the pathway
        :param now_sec: current time
        :param edge_latency_sec: latency of the direct edge between the previous point
            in the pathway, and the current step
        :param full_pathway_latency_sec: latency from the very start of the pathway.
        :return: Nothing
        """
        if not self._enabled:
            return

        now_ns = int(now_sec * 1e9)
        aggr_key = (",".join(edge_tags), hash_value, parent_hash)

        with self._lock:
            # Checked under the lock so no recording lands after go_dormant()'s flush.
            if self._dormant:
                return
            # Align the span into the corresponding stats bucket
            stats = self._buckets[now_ns - (now_ns % self._bucket_size_ns)].pathway_stats[aggr_key]
            stats.full_pathway_latency.add(full_pathway_latency_sec)
            stats.edge_latency.add(edge_latency_sec)
            stats.payload_size.add(payload_size)

    def track_kafka_produce(self, topic, partition, offset, now_sec, cluster_id=""):
        now_ns = int(now_sec * 1e9)
        key = PartitionKey(topic, partition, cluster_id)
        with self._lock:
            if self._dormant:
                return
            bucket_time_ns = now_ns - (now_ns % self._bucket_size_ns)
            self._buckets[bucket_time_ns].latest_produce_offsets[key] = max(
                offset, self._buckets[bucket_time_ns].latest_produce_offsets[key]
            )

    def track_kafka_commit(self, group, topic, partition, offset, now_sec, cluster_id=""):
        now_ns = int(now_sec * 1e9)
        key = ConsumerPartitionKey(group, topic, partition, cluster_id)
        with self._lock:
            if self._dormant:
                return
            bucket_time_ns = now_ns - (now_ns % self._bucket_size_ns)
            self._buckets[bucket_time_ns].latest_commit_offsets[key] = max(
                offset, self._buckets[bucket_time_ns].latest_commit_offsets[key]
            )

    def _serialize_buckets(self) -> list[dict]:
        """Serialize and update the buckets."""
        serialized_buckets = []
        serialized_bucket_keys = []
        for bucket_time_ns, bucket in self._buckets.items():
            bucket_aggr_stats = []
            backlogs = []
            serialized_bucket_keys.append(bucket_time_ns)

            for aggr_key, stat_aggr in bucket.pathway_stats.items():
                edge_tags, hash_value, parent_hash = aggr_key
                serialized_bucket = {
                    "EdgeTags": [compat.ensure_text(tag) for tag in edge_tags.split(",")],
                    "Hash": hash_value,
                    "ParentHash": parent_hash,
                    "PathwayLatency": stat_aggr.full_pathway_latency.to_proto(),
                    "EdgeLatency": stat_aggr.edge_latency.to_proto(),
                    "PayloadSize": stat_aggr.payload_size.to_proto(),
                }
                bucket_aggr_stats.append(serialized_bucket)
            for consumer_key, offset in bucket.latest_commit_offsets.items():
                commit_tags = [
                    "type:kafka_commit",
                    "consumer_group:" + consumer_key.group,
                    "topic:" + consumer_key.topic,
                    "partition:" + str(consumer_key.partition),
                ]
                if consumer_key.cluster_id:
                    commit_tags.append("kafka_cluster_id:" + consumer_key.cluster_id)
                backlogs.append({"Tags": commit_tags, "Value": offset})
            for producer_key, offset in bucket.latest_produce_offsets.items():
                produce_tags = [
                    "type:kafka_produce",
                    "topic:" + producer_key.topic,
                    "partition:" + str(producer_key.partition),
                ]
                if producer_key.cluster_id:
                    produce_tags.append("kafka_cluster_id:" + producer_key.cluster_id)
                backlogs.append({"Tags": produce_tags, "Value": offset})
            serialized_buckets.append(
                {
                    "Start": bucket_time_ns,
                    "Duration": self._bucket_size_ns,
                    "Stats": bucket_aggr_stats,
                    "Backlogs": backlogs,
                }
            )

        # Clear out buckets that have been serialized
        for key in serialized_bucket_keys:
            del self._buckets[key]

        return serialized_buckets

    def _flush_stats(self, payload: bytes) -> None:
        try:
            conn = get_connection(self._agent_url, self._timeout)
            conn.request("POST", self._endpoint, payload, self._headers)
            resp = conn.getresponse()
        except Exception:
            log.debug("failed to submit pathway stats to the Datadog agent at %s", self._agent_endpoint, exc_info=True)
            raise
        else:
            if resp.status == 404:
                log.error("Datadog agent does not support data streams monitoring. Upgrade to 7.34+")
                return
            elif resp.status >= 400:
                log.error(
                    "failed to send data stream stats payload, %s (%s) (%s) response from Datadog agent at %s",
                    resp.status,
                    resp.reason,
                    resp.read(),
                    self._agent_endpoint,
                )
            else:
                log.debug("sent %s to %s", _human_size(len(payload)), self._agent_endpoint)

    def periodic(self) -> None:
        if self._dormant:
            return
        self._flush_pending_stats()

    def go_dormant(self) -> None:
        """Flush pending stats once, then make periodic flushes no-ops until wake()."""
        self._dormant = True
        self._epoch += 1
        self._flush_pending_stats()

    def wake(self) -> None:
        """Resume periodic flushes after go_dormant()."""
        # A no-op when active, so an RC enable on an env-enabled processor keeps live pathways.
        if not self._dormant:
            return
        # Contexts created while dormant, or racing the toggle, must not carry into the enabled period.
        self._epoch += 1
        self._dormant = False

    def _flush_pending_stats(self) -> None:
        with self._lock:
            serialized_stats = self._serialize_buckets()

        if not serialized_stats:
            log.debug("No data streams reported. Skipping flushing.")
            return
        raw_payload: dict[str, Union[list[dict], str, list[str]]] = {
            "Service": self._service,
            "TracerVersion": self._version,
            "Lang": "python",
            "Stats": serialized_stats,
            "Hostname": self._hostname,
        }
        if config.env:
            raw_payload["Env"] = compat.ensure_text(config.env)
        if config.version:
            raw_payload["Version"] = compat.ensure_text(config.version)
        if p_tags := process_tags.process_tags_list:
            raw_payload["ProcessTags"] = p_tags

        payload = packb(raw_payload)
        compressed = gzip_compress(payload)
        try:
            self._flush_stats_with_backoff(compressed)
        except Exception as e:
            log.warning(
                "retry limit exceeded submitting pathway stats to %s (%s); "
                "the last 10 seconds of DSM data is dropped, DSM continues "
                "normally on the next flush. Frequent occurrences indicate "
                "agent->backend round-trip latency above 1s.",
                self._agent_endpoint,
                e,
            )

    def shutdown(self, timeout: Optional[float]) -> None:
        # A shut-down processor must not be flushed (and warn) again at exit.
        ddtrace_atexit.unregister(self._atexit_func)
        self._flush_pending_stats()
        self.stop(timeout)

    def decode_pathway(self, data: bytes) -> DataStreamsCtx:
        try:
            hash_value = struct.unpack("<Q", data[:8])[0]
            data = data[8:]
            pathway_start_ms, data = decode_var_int_64(data)
            current_edge_start_ms, data = decode_var_int_64(data)
            ctx = DataStreamsCtx(self, hash_value, float(pathway_start_ms) / 1e3, float(current_edge_start_ms) / 1e3)
            self._current_context.set(ctx)
            return ctx
        except (EOFError, TypeError, struct.error):
            return self.new_pathway()

    def decode_pathway_b64(self, data: Optional[Union[str, bytes]]) -> DataStreamsCtx:
        if not data:
            return self.new_pathway()

        decoded = native_decode_pathway_b64(data)
        if decoded is not None:
            hash_value, pathway_start_sec, current_edge_start_sec = decoded
            ctx = DataStreamsCtx(self, hash_value, pathway_start_sec, current_edge_start_sec)
            self._current_context.set(ctx)
            return ctx

        # Lenient base64 and malformed contexts keep the Python decoding semantics.
        if isinstance(data, str):
            binary_pathway = data.encode("utf-8")
        else:
            binary_pathway = data

        encoded_pathway = base64.b64decode(binary_pathway)
        data_streams_context = self.decode_pathway(encoded_pathway)
        return data_streams_context

    def new_pathway(self, now_sec: Optional[float] = None) -> DataStreamsCtx:
        """
        :param now_sec: optional start time of this path. Use for services like Kinesis which
                           we aren't getting path information for.
        """

        if not now_sec:
            now_sec = time.time()
        ctx = DataStreamsCtx(self, 0, now_sec, now_sec)
        self._current_context.set(ctx)
        return ctx

    def set_checkpoint(
        self,
        tags: list[str],
        now_sec: Optional[float] = None,
        payload_size: int = 0,
        span: Optional[Any] = None,
    ) -> DataStreamsCtx:
        """
        :param tags: a list of strings identifying the pathway and direction
        :param now_sec: The time in seconds to count as "now" when computing latencies
        :param payload_size: The size of the payload being sent in bytes
        """

        if not now_sec:
            now_sec = time.time()
        ctx = self._current_context.get()
        if ctx is None or ctx.epoch != self._epoch:
            ctx = self.new_pathway()
        else:
            ctx = copy.copy(ctx)
            self._current_context.set(ctx)
        if "direction:out" in tags:
            # Add the header for this now, as the callee doesn't have access
            # when producing
            payload_size += _pathway_b64_len(ctx) + len(PROPAGATION_KEY_BASE_64)
        ctx.set_checkpoint(tags, now_sec=now_sec, payload_size=payload_size, span=span)
        return ctx

    def try_sample_schema(self, topic):
        now_ms = time.time() * 1000

        sampler = self._schema_samplers.setdefault(topic, SchemaSampler())
        return sampler.try_sample(now_ms)

    def can_sample_schema(self, topic):
        now_ms = time.time() * 1000

        sampler = self._schema_samplers.setdefault(topic, SchemaSampler())
        return sampler.can_sample(now_ms)

    def get_schema(self, schema_name, iterator):
        return SchemaBuilder.get_schema(schema_name, iterator)


@lru_cache(maxsize=256)
def _compute_pathway_hash(
    service: str, env: str, base_hash_bytes: bytes, tags: tuple[str, ...], parent_hash: int
) -> tuple[int, str]:
    """Pathway hash of a checkpoint and its span tag value.

    Memoized: a steady-state pathway repeats the same inputs for every message.
    """
    b = service.encode("utf-8") + env.encode("utf-8") + base_hash_bytes + b"".join(t.encode("utf-8") for t in tags)
    node_hash = fnv1_64(b)
    hash_value = fnv1_64(struct.pack("<Q", node_hash) + struct.pack("<Q", parent_hash))
    return hash_value, str(hash_value)


def _var_int_64_len(v: int) -> int:
    """Length of encode_var_int_64(v), which emits at most MAX_VAR_LEN_64 + 1 bytes."""
    zigzag = (v >> 63) ^ (v << 1)
    return min(max(1, (zigzag.bit_length() + 6) // 7), MAX_VAR_LEN_64 + 1)


def _pathway_b64_len(ctx: DataStreamsCtx) -> int:
    """Length of ctx.encode_b64() (8 hash bytes and two varints, base64-encoded), computed without encoding."""
    encoded_len = (
        8 + _var_int_64_len(int(ctx.pathway_start_sec * 1e3)) + _var_int_64_len(int(ctx.current_edge_start_sec * 1e3))
    )
    return 4 * ((encoded_len + 2) // 3)


class DataStreamsCtx:
    def __init__(
        self, processor: DataStreamsProcessor, hash_value: int, pathway_start_sec: float, current_edge_start_sec: float
    ) -> None:
        self.processor = processor
        self.epoch = processor._epoch
        self.pathway_start_sec = pathway_start_sec
        self.current_edge_start_sec = current_edge_start_sec
        self.hash = hash_value
        self.service = compat.ensure_text(config._get_service(DEFAULT_SERVICE_NAME))
        self.env = compat.ensure_text(config.env or "none")
        # loop detection logic
        self.previous_direction = ""
        self.closest_opposite_direction_hash = 0
        self.closest_opposite_direction_edge_start = current_edge_start_sec

    def encode(self) -> bytes:
        return (
            struct.pack("<Q", self.hash)
            + encode_var_int_64(int(self.pathway_start_sec * 1e3))
            + encode_var_int_64(int(self.current_edge_start_sec * 1e3))
        )

    def encode_b64(self) -> str:
        native_encoded = native_encode_pathway_b64(self.hash, self.pathway_start_sec, self.current_edge_start_sec)
        if native_encoded is not None:
            return native_encoded
        encoded_pathway = self.encode()
        binary_pathway = base64.b64encode(encoded_pathway)
        data_streams_context = binary_pathway.decode("utf-8")
        return data_streams_context

    def _compute_hash(self, tags, parent_hash):
        tag_key = tuple(map(str.__str__, tags))
        return _compute_pathway_hash(self.service, self.env, process_tags.base_hash_bytes, tag_key, parent_hash)[0]

    def set_checkpoint(
        self,
        tags: list[str],
        now_sec: Optional[float] = None,
        edge_start_sec_override: Optional[float] = None,
        pathway_start_sec_override: Optional[float] = None,
        payload_size: int = 0,
        span: Optional[Any] = None,
    ) -> None:
        """
        :param tags: a list of tags identifying the pathway and direction
        :param now_sec: The time in seconds to count as "now" when computing latencies
        :param edge_start_sec_override: Use this to override the starting time of an edge
        :param pathway_start_sec_override: Use this to override the starting time of a pathway
        """
        if not now_sec:
            now_sec = time.time()
        tags = sorted(tags)
        direction = ""
        for t in tags:
            if t.startswith("direction:"):
                direction = t
                break
        if direction == self.previous_direction:
            self.hash = self.closest_opposite_direction_hash
            if self.hash == 0:
                # if the closest hash from opposite direction is 0, that means we produce in a loop, without consuming
                # in that case, we don't want the pathway to be longer and longer, but we want to restart a new pathway.
                self.current_edge_start_sec = now_sec
                self.pathway_start_sec = now_sec
            else:
                self.current_edge_start_sec = self.closest_opposite_direction_edge_start
        else:
            self.previous_direction = direction
            self.closest_opposite_direction_hash = self.hash
            self.closest_opposite_direction_edge_start = now_sec

        if edge_start_sec_override:
            self.current_edge_start_sec = edge_start_sec_override

        if pathway_start_sec_override:
            self.pathway_start_sec = pathway_start_sec_override

        parent_hash = self.hash
        tag_key = tuple(map(str.__str__, tags))
        hash_value, hash_tag = _compute_pathway_hash(
            self.service, self.env, process_tags.base_hash_bytes, tag_key, parent_hash
        )
        if span:
            span._set_attribute("pathway.hash", hash_tag)
        edge_latency_sec = max(now_sec - self.current_edge_start_sec, 0.0)
        pathway_latency_sec = max(now_sec - self.pathway_start_sec, 0.0)
        self.hash = hash_value
        self.current_edge_start_sec = now_sec
        self.processor.on_checkpoint_creation(
            hash_value, parent_hash, tags, now_sec, edge_latency_sec, pathway_latency_sec, payload_size=payload_size
        )


class DsmPathwayCodec:
    """
    DsmPathwayCodec is responsible for:
        - encoding and injecting DSM pathway context into produced message headers
        - extracting and decoding DSM pathway context from consumed message headers
    """

    @staticmethod
    def encode(ctx: DataStreamsCtx, carrier: dict) -> None:
        if not isinstance(ctx, DataStreamsCtx) or not ctx or not ctx.hash:
            return
        carrier[PROPAGATION_KEY_BASE_64] = ctx.encode_b64()

    @staticmethod
    def decode(carrier: dict, data_streams_processor: DataStreamsProcessor) -> DataStreamsCtx:
        if not carrier:
            return data_streams_processor.new_pathway()

        ctx = None
        if PROPAGATION_KEY_BASE_64 in carrier:
            # decode V2 base64 encoding
            ctx = data_streams_processor.decode_pathway_b64(carrier[PROPAGATION_KEY_BASE_64])
        elif PROPAGATION_KEY in carrier:
            # decode V1 encoding
            ctx = data_streams_processor.decode_pathway(carrier[PROPAGATION_KEY])

            if ctx.hash == 0:
                try:
                    # cover case where base64 encoding was included under depcreated key
                    ctx = data_streams_processor.decode_pathway_b64(carrier[PROPAGATION_KEY])
                except Exception:
                    ctx = None
        if not ctx:
            return data_streams_processor.new_pathway()
        return ctx


def _atexit(obj=None) -> None:
    try:
        # Data streams tries to flush data on shutdown.
        # Adding a try except here to ensure we don't crash the application if the agent is killed before
        # the application for example.
        if obj is not None:
            obj.shutdown(SHUTDOWN_TIMEOUT)
    except ServiceStatusError:
        # Already shut down, e.g. a processor that data_streams_processor(reset=True) replaced.
        pass
    except Exception as e:
        if config._data_streams_enabled:
            log.warning("Failed to shutdown data streams processor: %s", repr(e))
