"""WSGI event definitions for contrib integrations; tracing owns the contract."""

from ddtrace._trace.wsgi import WSGIEvents as WSGIEvents
from ddtrace._trace.wsgi import WSGIRequestEvent as WSGIRequestEvent
from ddtrace._trace.wsgi import WSGIResponseEvent as WSGIResponseEvent
