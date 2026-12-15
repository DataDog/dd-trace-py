import asyncio
from concurrent import futures
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import os
import socket
import socketserver
from threading import Event
from threading import Thread
from typing import Any


class _AllocatedPort(int):
    """A port the operating system assigned, which worker_port leaves unchanged."""


# Base ports at or above this value belong to the second family, which gets its own slot within each worker's stride.
_SECOND_PORT_FAMILY_START = 10000
_SECOND_PORT_FAMILY_SLOT = 50


def worker_port(base):
    """
    Return base shifted by the pytest-xdist worker number, so that concurrent workers never bind the same port.

    The shift is 100 * (worker number + 1), so that even the first worker stays off the base ports, where the test
    agent service listens for OTLP (4317 and 4318). Base ports from 10000 up get 50 more, so that no two base ports
    meet on the same port across workers. There is no shift without xdist. A base of 0 (any free port) and a port the
    operating system assigned, which captured requests report, are left alone, so a port read back from a server can
    be passed in again. It reads the environment, which subprocess tests inherit, so a test and the subprocess it
    spawns agree on the port. Tests pass the base port to the capture helpers below, which shift it.
    """
    digits = "".join(c for c in os.environ.get("PYTEST_XDIST_WORKER", "") if c.isdigit())
    if not base or isinstance(base, _AllocatedPort) or not digits:
        return base
    slot = _SECOND_PORT_FAMILY_SLOT if base >= _SECOND_PORT_FAMILY_START else 0
    return base + 100 * (int(digits) + 1) + slot


def create_grpc_server(servicer, add_servicer_to_server, instrumented=True, port=4317):
    """Return an unstarted gRPC server and its bind result.

    For TCP, the result is the bound port after any xdist worker offset. Set port to 0 to let the OS choose a free port.
    """
    import grpc

    server_factory = grpc.server if instrumented else getattr(grpc.server, "__wrapped__", grpc.server)
    server = server_factory(futures.ThreadPoolExecutor(max_workers=1))
    add_servicer_to_server(servicer, server)
    if isinstance(port, int):
        port = worker_port(port)
    address = port if isinstance(port, str) else "[::]:%d" % port
    bound_port = server.add_insecure_port(address)
    assert bound_port > 0
    if isinstance(port, int) and port:
        assert bound_port == port
    return server, bound_port


def metric_names(requests):
    return {
        metric.name
        for request in requests
        for resource_metrics in request.resource_metrics
        for scope_metrics in resource_metrics.scope_metrics
        for metric in scope_metrics.metrics
    }


@contextmanager
def capture_otlp_metrics(protocol):
    if protocol == "grpc":
        capture = _capture_grpc_metrics
    elif protocol == "http/protobuf":
        capture = _capture_http_metrics
    else:
        raise ValueError("Unsupported OTLP protocol: %s" % protocol)

    with capture() as requests:
        yield requests


@contextmanager
def capture_otlp_traces(protocol, port=None):
    if protocol == "grpc":
        capture = _capture_grpc_traces
        port = 4317 if port is None else port
    elif protocol == "http/protobuf":
        capture = _capture_http_traces
        port = 4318 if port is None else port
    else:
        raise ValueError("Unsupported OTLP protocol: %s" % protocol)

    with capture(port) as requests:
        yield requests


@contextmanager
def _capture_grpc_metrics():
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse

    try:
        import grpc  # noqa: F401
    except ImportError:
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

        with _capture_grpclib_requests(
            "/opentelemetry.proto.collector.metrics.v1.MetricsService/Export",
            ExportMetricsServiceRequest,
            ExportMetricsServiceResponse,
            4317,
        ) as requests:
            yield requests
        return

    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2_grpc import MetricsServiceServicer
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2_grpc import add_MetricsServiceServicer_to_server

    with _capture_grpc_requests(
        MetricsServiceServicer, add_MetricsServiceServicer_to_server, ExportMetricsServiceResponse, 4317
    ) as requests:
        yield requests


@contextmanager
def _capture_grpc_traces(port):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import TraceServiceServicer
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import add_TraceServiceServicer_to_server

    with _capture_grpc_requests(
        TraceServiceServicer, add_TraceServiceServicer_to_server, ExportTraceServiceResponse, port
    ) as requests:
        yield requests


class _CapturedGRPCRequests(list[Any]):
    port: int


@contextmanager
def _capture_grpc_requests(servicer_type, add_servicer_to_server, response_type, port):
    class Service(servicer_type):
        def __init__(self):
            self.requests = _CapturedGRPCRequests()

        def Export(self, request, context):
            self.requests.append(request)
            return response_type()

    service = Service()
    server, bound_port = create_grpc_server(service, add_servicer_to_server, instrumented=False, port=port)
    service.requests.port = _AllocatedPort(bound_port)
    server.start()
    try:
        yield service.requests
    finally:
        server.stop(2).wait()


@contextmanager
def _capture_grpclib_requests(method, request_type, response_type, port):
    from grpclib.const import Cardinality
    from grpclib.const import Handler
    from grpclib.server import Server

    requests = []

    class Service:
        async def export(self, stream):
            requests.append(await stream.recv_message())
            await stream.send_message(response_type())

        def __mapping__(self):
            return {method: Handler(self.export, Cardinality.UNARY_UNARY, request_type, response_type)}

    started = Event()
    state = {}

    def run_server():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        server = Server([Service()], loop=loop)
        state.update(loop=loop, server=server)
        loop.run_until_complete(server.start("127.0.0.1", port))
        started.set()
        loop.run_forever()
        server.close()
        loop.run_until_complete(server.wait_closed())
        loop.close()

    thread = Thread(target=run_server, daemon=True)
    thread.start()
    assert started.wait(5), "Timed out starting the mock OTLP gRPC server"
    try:
        yield requests
    finally:
        state["loop"].call_soon_threadsafe(state["loop"].stop)
        thread.join(2)


@contextmanager
def _capture_http_metrics():
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

    with _capture_http_requests(4317, ExportMetricsServiceRequest) as requests:
        yield requests


@contextmanager
def _capture_http_traces(port):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    with _capture_http_requests(port, ExportTraceServiceRequest) as requests:
        yield requests


class _CapturedHTTPRequests(list[Any]):
    port: int


@contextmanager
def _capture_http_requests(port, request_type=None, include_headers=False):
    requests = _CapturedHTTPRequests()

    class RequestHandler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if include_headers:
                request = (self.path, dict(self.headers), body)
            elif request_type is None:
                request = body
            else:
                request = request_type()
                request.ParseFromString(body)
            requests.append(request)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.wfile.flush()

        def log_message(self, format_string, *args):
            pass

    if isinstance(port, str):
        server = socketserver.UnixStreamServer(port, RequestHandler)
    else:
        server = ThreadingHTTPServer(("127.0.0.1", worker_port(port)), RequestHandler)
        server.daemon_threads = False
        requests.port = _AllocatedPort(server.server_port)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield requests
    finally:
        try:
            server.shutdown()
            thread.join(timeout=5)
        finally:
            server.server_close()
        assert not thread.is_alive(), "HTTP test receiver did not stop"


@contextmanager
def capture_otlp_signal(signal, protocol):
    if protocol == "http/protobuf":
        with _capture_http_requests(14319, include_headers=True) as requests:
            yield requests
        return

    try:
        import grpc  # noqa: F401
    except ImportError:
        if signal == "logs":
            from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
            from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse

            request_type, response_type = ExportLogsServiceRequest, ExportLogsServiceResponse
            method = "/opentelemetry.proto.collector.logs.v1.LogsService/Export"
        else:
            from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
            from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse

            request_type, response_type = ExportMetricsServiceRequest, ExportMetricsServiceResponse
            method = "/opentelemetry.proto.collector.metrics.v1.MetricsService/Export"
        with _capture_grpclib_requests(method, request_type, response_type, 14317) as requests:
            yield requests
        return

    if signal == "logs":
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2_grpc import LogsServiceServicer
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2_grpc import add_LogsServiceServicer_to_server

        servicer, add_servicer, response = (
            LogsServiceServicer,
            add_LogsServiceServicer_to_server,
            ExportLogsServiceResponse,
        )
    else:
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2_grpc import MetricsServiceServicer
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2_grpc import (
            add_MetricsServiceServicer_to_server,
        )

        servicer, add_servicer, response = (
            MetricsServiceServicer,
            add_MetricsServiceServicer_to_server,
            ExportMetricsServiceResponse,
        )

    with _capture_grpc_requests(servicer, add_servicer, response, 14317) as requests:
        yield requests


@contextmanager
def capture_dogstatsd_packets(port):
    """Capture the DogStatsD packets sent to the UDP port of localhost while the context is open."""
    packets = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", worker_port(port)))
    sock.settimeout(0.05)
    stopped = Event()

    def receive():
        while not stopped.is_set():
            try:
                packets.append(sock.recv(65535))
            except socket.timeout:
                pass

    thread = Thread(target=receive, daemon=True)
    thread.start()
    try:
        yield packets
    finally:
        stopped.set()
        thread.join()
        sock.setblocking(False)
        try:
            while True:
                packets.append(sock.recv(65535))
        except BlockingIOError:
            pass
        sock.close()
