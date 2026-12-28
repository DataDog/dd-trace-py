from __future__ import annotations

from functools import wraps
import sys
from typing import TYPE_CHECKING
from typing import Callable
from typing import Optional
from typing import TypeVar

from ddtrace import config as ddconfig
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)


if TYPE_CHECKING:
    if sys.version_info >= (3, 10):
        from typing import ParamSpec
    else:
        from typing_extensions import ParamSpec  # Python < 3.10

    # Only referenced from (lazily-evaluated) annotations, so py3.9
    # environments without typing_extensions can still import this module.
    _P = ParamSpec("_P")


def _noop_decorator(func):
    return func


_R = TypeVar("_R")


def _catch_and_log_exceptions(func: Callable[_P, _R]) -> Callable[_P, Optional[_R]]:
    """This decorator is meant to be used around all methods of the Test Visibility classes.
    No uncaught errors should ever reach the integration-side, and potentially cause crashes.
    """

    @wraps(func)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Optional[_R]:
        try:
            return func(*args, **kwargs)
        except Exception:  # noqa: E722
            log.error(
                "Uncaught exception occurred while calling %s",
                getattr(func, "__name__", str(func)),
                exc_info=True,
            )
            return None

    return wrapper


if ddconfig._raise:
    _catch_and_log_decorator = _noop_decorator
