"""Compatibility imports for the shared event definitions."""

from ddtrace.internal.core.events.http import HttpBaseEvent as HttpBaseEvent
from ddtrace.internal.core.events.http import HttpRequestBaseEvent as HttpRequestBaseEvent
from ddtrace.internal.core.events.http import JsonType as JsonType
from ddtrace.internal.core.events.http import _HttpBaseResponse as _HttpBaseResponse
from ddtrace.internal.core.events.http import _HttpResponse as _HttpResponse
from ddtrace.internal.core.events.http import _HttpResponseWithReason as _HttpResponseWithReason
from ddtrace.internal.core.events.http import _HttpResponseWithStatus as _HttpResponseWithStatus
from ddtrace.internal.core.events.http import _HttpResponseWithStatusCode as _HttpResponseWithStatusCode
