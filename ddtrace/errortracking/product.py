"""
This is the entry point for the Error Tracking automatic reporting of handled exception.
"""

from ddtrace.internal.settings.errortracking import config


requires = ["tracer"]


def post_preload() -> None:
    pass


def enabled() -> bool:
    return bool(config.enabled)


def instrument() -> None:
    from ddtrace.errortracking._handled_exceptions.collector import HandledExceptionCollector

    HandledExceptionCollector.enable()


def start() -> None:
    instrument()


def restart(join: bool = False) -> None:
    pass


def stop(join: bool = False) -> None:
    from ddtrace.errortracking._handled_exceptions.collector import HandledExceptionCollector

    HandledExceptionCollector.disable()
