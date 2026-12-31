from ddtrace.appsec._asm_request_context import _on_context_ended
from ddtrace.internal import core


def listen() -> None:
    core.on("context.ended.request.tornado", _on_context_ended)
